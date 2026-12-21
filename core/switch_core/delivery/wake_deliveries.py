"""Messages held for an agent whose cloud device is waking.

A message to an agent on a Switch Cloud box that is asleep, starting or
reconnecting wakes the box, and the room is told "I'll pick this up as soon
as it's back". The message is already the agent's own event in
`agent_events`; what could go wrong is the agent never being sent it. A
controller stream attaches each agent from a cursor (`controller_stream.py`),
and an agent attached at its head (one bound to the controller after it
connected, or one whose controller resumes past a message it was never sent)
starts just past the message. A controller's relay also drops anything
numbered at or below what it has already seen, so sending the same number
again later doesn't help.

So the promise is kept in three places, each with a row of `wake_deliveries`
saying the message is owed. A row holds ids only, never the message.

- **Held** (`record_held`): the recipient that posted the waking line records
  it, once per message, after the message has committed: the only cost on
  the message path, and only for an agent whose box is not live. At most
  `MAX_HELD_PER_ROOM` are held for one agent in one room, counted under a
  lock of the pair; past that the message's own event is dropped and the
  room is told at once to send it again (`NOTICE_OVER_CAP`).
- **Delivered** (`deliver_on_attach`): whenever a controller stream attaches
  the agent, on whichever Core process holds it, before anything is sent.
  Every pending message numbered above the cursor is sent by that stream as
  it is. If any is at or below it, all the pending ones are moved to the
  agent's head, oldest first (`EventBuffer.requeue_at_head`), so the stream
  sends them in order and the relay takes them as new. Nothing above the
  cursor has been sent when this runs, so moving one sends it once. A row
  is marked delivered only once the stream has sent it (`mark_sent`), so one
  lost with a dropped socket is looked at again by the next attach. The rows
  are locked for the decision (`FOR UPDATE`, waiting for a sweep that holds
  one, whose transactions are short), so two processes attaching the same
  agent never both move it. A Core restart loses nothing: the rows are in
  Postgres, and the stream that attaches after it delivers.
- **Settled** (`WakeDeliverySweeper`): every few seconds, in every process,
  for the workspaces with a row open, each row in a savepoint of its own so
  one that fails can't hold up the rest. A message the agent started a turn on
  (or, once it was sent, answered after) is done. One still not taken
  `WAKE_DELIVERY_TIMEOUT` after it was held (`WAKE_ROOM_TIMEOUT` while the
  box waits for room on a new machine; and `WAKE_DELIVERY_TIMEOUT` from when
  it was sent, for one sent late) gets one fixed line in its thread,
  as the agent, saying why where Core can tell, and its own event, if it
  was never sent, is deleted, so it is never delivered late after the room
  was told to send it again. The line is keyed per row, so a retry, or two processes, post it
  once. A settled row is deleted at once. A timeout logs the paging line
  `Core ALERT: a message held while a box woke wasn't taken`, ids only, and
  raises the team's alert A21 for the box.

Nothing is delivered, or said, for a person who has since left the room
(or whose account went, which takes the row with it), in a room frozen or
archived since, for an agent no longer in the room (its own events went with
it), or for a deleted message. For a suspended agent or owner nothing is
delivered, and the room gets the pause line at once. A room that refuses the
line for good settles the row, and no row stays open past `MAX_OPEN_AGE`.
A21 clears only when a later held message on the box is taken (or, by the
alert evaluator, after a day or once the box is gone).
An agent on its owner's own computer, or on a cloud machine of the first
kind, is never held here: their behaviour is as it was.

The sweep also watches the controllers this process holds (`check_unbound`):
an agent placed on a box whose controller has been connected here for
`UNBOUND_ALERT_AFTER` without the agent being bound to it is healed first:
the controller's bindings are read again, as the signal that went missing
would have had them read. Only one still unbound at the next check logs
`Core ALERT: an agent placed on a connected box isn't bound` and raises A22.

Stopped for an access reason (the sender left, the room was frozen or
archived, the agent or its owner was suspended), a held message's own event
is deleted in the same transaction, so no stream can send it after.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol

from sqlalchemy import and_, delete, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from switch_core.clients.admin_messages import AUTO_REPLY_FLAG, SAID_FOR_AGENT_FLAG
from switch_core.db.models import (
    Agent,
    AgentDefinition,
    AgentEventRow,
    AgentSessionActivityItem,
    Client,
    ClientRoom,
    CloudMachine,
    MachineWorkspace,
    Message,
    Room,
    TenantMember,
    User,
    WakeDelivery,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import admin_stopped, owner_stopped
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.db.tenant_lookup import tenants_with_wake_deliveries_open
from switch_core.delivery.device_lines import (
    _cloud_machine_admin_stopped_message,
    _cloud_machine_stopped_message,
    _hosted_block_message,
)
from switch_core.gateway.cloud_controllers import waiting_for_room
from switch_core.observability.catalogue import WAKE_DELIVERIES
from switch_core.observability.metrics import metrics
from switch_core.room_read_only import RoomReadOnly, read_only_state
from switch_core.tenant_context import no_tenant
from switch_core.visibility.alerts import (
    Condition,
    Verdict,
    apply_alert,
    open_alerts,
)
from switch_core.visibility.box_identity import box_keyed_id
from switch_core.visibility.hosted_access import block_reason_in
from switch_core.visibility.reason_codes import StopReason

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.bridges.agent.protocol.controller_presence import (
        ControllerPresence,
    )
    from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
    from switch_core.visibility.keyed_id import KeyedIdKey

logger = logging.getLogger(__name__)

#: How long a held message may wait for its agent to start on it before the
#: room is told. A box wakes in about half a minute (its image is kept on the
#: machine it ran on, and its disk is kept), and its agent starts a turn
#: seconds after: 2 minutes is four wakes, and short enough that the person
#: isn't left wondering.
WAKE_DELIVERY_TIMEOUT = timedelta(minutes=2)
#: How long instead while the box scaler says the box is waiting for room: a
#: new machine has to join the cluster and pull the box's image first.
WAKE_ROOM_TIMEOUT = timedelta(minutes=10)
#: At most this many held messages for one agent in one room at a time: the
#: bound on what can be made to wait by writing to an agent whose box sleeps.
#: Past it the message isn't kept: the room is told at once to send it again.
MAX_HELD_PER_ROOM = 20
#: The most any held message stays open, whatever happens to it: past this
#: one still open (a line that keeps failing to post, say) is deleted with an
#: error, so nothing holds a workspace in the sweep for ever.
MAX_OPEN_AGE = timedelta(hours=1)
#: How often the sweep looks, in every process.
SWEEP_INTERVAL_SECONDS = 5.0
#: How long an agent placed on a box whose controller is connected here may
#: go unbound before the team is told, and how often that is looked at.
UNBOUND_ALERT_AFTER = timedelta(seconds=60)
UNBOUND_CHECK_SECONDS = 30.0

OPEN_STATES = ("pending", "delivered", "notifying")

Cause = Literal["waking", "reconnecting"]

NOTICE_DEVICE_DIDNT_START = (
    "Sorry, I couldn't get to your message. My cloud device didn't finish "
    "starting. Please send it again."
)
NOTICE_AGENT_DIDNT_CONNECT = (
    "Sorry, I couldn't get to your message. My cloud device started, but I "
    "didn't connect to Switch in time. Please send it again."
)
# For a message the agent was sent: it is kept, so it is never asked for again.
NOTICE_NOT_STARTED_YET = (
    "I have your message but haven't started on it yet. I'll answer as soon as I can."
)
NOTICE_GENERIC = "Sorry, I couldn't get to your message. Please send it again."
NOTICE_OVER_CAP = (
    "I'm still starting and can't keep any more messages. Please send that "
    "again in a minute."
)

# The paging lines (`deploy/hosted/contract/log-lines.json`): fixed words, then ids.
TIMEOUT_ALERT_WORDS = "Core ALERT: a message held while a box woke wasn't taken"
UNBOUND_ALERT_WORDS = "Core ALERT: an agent placed on a connected box isn't bound"


def notice_key(delivery_id: str) -> str:
    """The sender's key the room's line for a held message is posted under."""
    return f"wake-timeout:{delivery_id}"


def _count(outcome: str, cause: str) -> None:
    metrics().increment(WAKE_DELIVERIES, {"outcome": outcome, "cause": cause})


# ── Held ─────────────────────────────────────────────────────────────────────

HoldResult = Literal["held", "already", "over_cap"]


async def _drop_own_event(session: AsyncSession, row: WakeDelivery) -> None:
    """Delete the held message's own event, in the caller's transaction, so
    no stream can send it after this commits."""
    await _drop_own_event_of(session, row.agent_id, row.room_id, row.message_key)


async def _drop_own_event_of(
    session: AsyncSession, agent_id: str, room_id: str, message_key: str
) -> None:
    await session.execute(
        delete(AgentEventRow).where(
            AgentEventRow.agent_id == agent_id,
            AgentEventRow.message_key == message_key,
            AgentEventRow.room_id == room_id,
        )
    )


async def record_held(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    agent_id: str,
    room_id: str,
    message_key: str,
    room_seq: int,
    reply_thread_root: str | None,
    sender: str,
    controller_id: str,
    machine_id: str | None,
    cause: Cause,
    now: datetime,
) -> HoldResult:
    """Record that the message is owed to the agent. Once per message: a
    second record of the same one changes nothing (`already`). The person who
    sent it is kept only while they are a member of the room, which is what
    later stops a delivery, or a line, for someone who has left it.

    At most `MAX_HELD_PER_ROOM` are open for the agent in the room, counted
    under a lock of the pair so two writers can't both take the last place.
    Past it (`over_cap`) the message's own event is deleted with the refusal,
    so it can't arrive after the caller tells the room to send it again."""
    async with tenant_session(session_factory, tenant_id) as session:
        await session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext(literal(f"wake:{agent_id}:{room_id}"))
                )
            )
        )
        held = await session.scalar(
            select(func.count())
            .select_from(WakeDelivery)
            .where(
                WakeDelivery.agent_id == agent_id,
                WakeDelivery.room_id == room_id,
                WakeDelivery.state.in_(OPEN_STATES),
            )
        )
        if (held or 0) >= MAX_HELD_PER_ROOM:
            await _drop_own_event_of(session, agent_id, room_id, message_key)
            await session.commit()
            _count("over_cap", cause)
            logger.warning(
                "Agent %s already has %d messages held in room %s while its "
                "cloud device wakes; message %s not kept, the room is told",
                agent_id,
                MAX_HELD_PER_ROOM,
                room_id,
                message_key,
            )
            return "over_cap"
        found = (
            await session.execute(
                select(Client.id, Client.user_id)
                .join(
                    ClientRoom,
                    and_(
                        ClientRoom.client_id == Client.id, ClientRoom.room_id == room_id
                    ),
                )
                .where(Client.transport_user_id == sender)
            )
        ).first()
        sender_client_id, sender_user_id = (None, None) if found is None else found
        inserted = await session.scalar(
            insert(WakeDelivery)
            .values(
                tenant_id=tenant_id,
                agent_id=agent_id,
                room_id=room_id,
                message_key=message_key,
                room_seq=room_seq,
                reply_thread_root=reply_thread_root,
                sender_client_id=sender_client_id,
                sender_user_id=sender_user_id,
                controller_id=controller_id,
                machine_id=machine_id,
                cause=cause,
                state="pending",
                created_at=now,
                due_at=now + WAKE_DELIVERY_TIMEOUT,
            )
            .on_conflict_do_nothing(constraint="uq_wake_deliveries")
            .returning(WakeDelivery.id)
        )
        await session.commit()
    if inserted is None:
        return "already"
    _count("held", cause)
    logger.info(
        "Held message %s for agent %s in room %s while its cloud device "
        "is %s (delivery %s)",
        message_key,
        agent_id,
        room_id,
        cause,
        inserted,
    )
    return "held"


# ── Shared reads ─────────────────────────────────────────────────────────────


async def _own_event_seq(session: AsyncSession, row: WakeDelivery) -> int | None:
    """The number of the held message's own event, or None when it is gone:
    the agent left the room, the message was deleted, or it aged out."""
    seq = await session.scalar(
        select(AgentEventRow.seq)
        .where(
            AgentEventRow.agent_id == row.agent_id,
            AgentEventRow.message_key == row.message_key,
            AgentEventRow.room_id == row.room_id,
        )
        .order_by(AgentEventRow.seq)
        .limit(1)
    )
    return None if seq is None else int(seq)


async def _sender_left(session: AsyncSession, row: WakeDelivery) -> bool:
    """Whether the person who sent it was a member of the room and is no
    longer: nothing is delivered for them, or said to them."""
    if row.sender_client_id is None:
        return False
    still = await session.scalar(
        select(
            exists().where(
                ClientRoom.client_id == row.sender_client_id,
                ClientRoom.room_id == row.room_id,
            )
        )
    )
    return not still


@dataclass(frozen=True)
class _Stop:
    """Why nothing more is delivered for a held message: `why` for the log,
    and the fixed line the room is owed for it, or None when nothing may be
    said there (the person left, or the room takes no posts)."""

    why: str
    line: str | None


async def _undeliverable(session: AsyncSession, row: WakeDelivery) -> _Stop | None:
    """Whether the message is no longer to be delivered: the person who sent
    it left the room, the room was frozen or archived, or the agent or its
    owner was suspended. None while none of those holds."""
    if await _sender_left(session, row):
        return _Stop("the person who sent it left the room", None)
    room = await session.get(Room, row.room_id)
    if room is None or read_only_state(room) is not None:
        return _Stop("the room takes no new posts", None)
    agent = await session.get(Agent, row.agent_id)
    suspended = agent is None or agent.suspended_at is not None
    if not suspended and agent is not None and agent.owner_id is not None:
        suspended = bool(
            await session.scalar(
                select(User.suspended_at.is_not(None)).where(User.id == agent.owner_id)
            )
        )
    if suspended:
        return _Stop(
            "the agent or its owner is suspended",
            _hosted_block_message(StopReason.PAUSED_BY_SWITCH.value, None),
        )
    return None


async def _taken(session: AsyncSession, row: WakeDelivery, *, sent: bool) -> bool:
    """Whether the agent has the message in hand: a turn or a queued message
    names it. Once it was sent (`sent`), also a turn in the room since it was
    held that names no message (a host from before turns said which message
    they answer), or something the agent said in the room after it, other
    than what Switch says in its name. Never those for a message it may not
    have been sent: a later answer was to something else."""
    names_it = AgentSessionActivityItem.message_id == row.message_key
    started = await session.scalar(
        select(
            exists().where(
                AgentSessionActivityItem.agent_id == row.agent_id,
                or_(
                    names_it,
                    and_(
                        AgentSessionActivityItem.item_id == TURN_ITEM_ID,
                        AgentSessionActivityItem.message_id.is_(None),
                        AgentSessionActivityItem.room_id == row.room_id,
                        AgentSessionActivityItem.created_at >= row.created_at,
                    ),
                )
                if sent
                else names_it,
            )
        )
    )
    if started or not sent:
        return bool(started)
    agent_client = select(Agent.client_id).where(Agent.id == row.agent_id)
    answered = await session.scalar(
        select(
            exists().where(
                Message.room_id == row.room_id,
                Message.seq > row.room_seq,
                Message.sender_client_id == agent_client.scalar_subquery(),
                ~Message.content.has_key(AUTO_REPLY_FLAG),
                ~Message.content.has_key(SAID_FOR_AGENT_FLAG),
            )
        )
    )
    return bool(answered)


async def _settle(session: AsyncSession, row: WakeDelivery, outcome: str) -> None:
    """The row is settled: deleted at once, counted."""
    await session.delete(row)
    _count(outcome, row.cause)


async def _stop(session: AsyncSession, row: WakeDelivery, stop: _Stop) -> bool:
    """Act on a stop, in the caller's transaction: the message's own event
    goes with it, so a stream attaching from below it sends nothing. With no
    line owed the row is settled; with one, it waits for the sweep to post
    it (`notifying`). True when a line is owed."""
    logger.info(
        "Held message for agent %s not delivered: %s (delivery %s)",
        row.agent_id,
        stop.why,
        row.id,
    )
    await _drop_own_event(session, row)
    if stop.line is None:
        await _settle(session, row, "cancelled")
        return False
    row.state = "notifying"
    return True


# ── Delivered ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WakeDeliveries:
    """What a controller stream asks when it attaches an agent, and tells
    once it has sent a held message (`controller_stream`)."""

    session_factory: async_sessionmaker[AsyncSession]
    buffer: EventBuffer

    async def deliver_on_attach(
        self, tenant_id: str, agent_id: str, cursor: int
    ) -> dict[int, str]:
        """Make sure the stream attaching `agent_id` at `cursor` sends every
        message held for it, oldest first, once (see the module's doc).
        Called before the stream sends the agent anything. Returns, by the
        number the stream will send each under, the held messages it owes:
        each is marked delivered only once the stream has sent it
        (`mark_sent`), so one lost with a dropped socket is still pending at
        the next attach."""
        moved: list[int] = []
        watch: dict[int, str] = {}
        async with tenant_session(self.session_factory, tenant_id) as session:
            rows = (
                await session.scalars(
                    select(WakeDelivery)
                    .where(
                        WakeDelivery.agent_id == agent_id,
                        WakeDelivery.state == "pending",
                    )
                    .order_by(WakeDelivery.created_at, WakeDelivery.room_seq)
                    .with_for_update()
                )
            ).all()
            if not rows:
                return watch
            owed: list[tuple[WakeDelivery, int]] = []
            for row in rows:
                stop = await _undeliverable(session, row)
                if stop is not None:
                    await _stop(session, row, stop)
                    continue
                seq = await _own_event_seq(session, row)
                if seq is None:
                    await _settle(session, row, "cancelled")
                else:
                    owed.append((row, seq))
            skipped = any(seq <= cursor for _row, seq in owed)
            for row, seq in sorted(owed, key=lambda pair: pair[1]):
                if not skipped:
                    watch[seq] = row.id
                    continue
                if await _taken(session, row, sent=False):
                    await _settle(session, row, "done")
                    continue
                new_seq = await self.buffer.requeue_at_head(
                    session, tenant_id=tenant_id, agent_id=agent_id, seq=seq
                )
                if new_seq is None:
                    await _settle(session, row, "cancelled")
                    continue
                row.delivered_seq = new_seq
                watch[new_seq] = row.id
                moved.append(new_seq)
                _count("requeued", row.cause)
            await session.commit()
        for new_seq in moved:
            self.buffer.ring(agent_id, new_seq)
        if owed:
            logger.info(
                "Delivering %d held message(s) to agent %s as its controller "
                "attached it at %s%s",
                len(owed),
                agent_id,
                cursor,
                f", moved to {moved}" if moved else "",
            )
        return watch

    async def mark_sent(self, tenant_id: str, delivery_id: str) -> None:
        """The stream has sent the held message: from now on its grace runs
        from here, and a later answer from the agent counts for it."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            marked = await session.scalar(
                update(WakeDelivery)
                .where(WakeDelivery.id == delivery_id, WakeDelivery.state == "pending")
                .values(state="delivered", delivered_at=datetime.now(UTC))
                .returning(WakeDelivery.cause)
            )
            await session.commit()
        if marked is not None:
            _count("delivered", marked)


# ── Settled ──────────────────────────────────────────────────────────────────


class PostAsAgent(Protocol):
    """`MessageRouter.post_as_agent`: a keyed notice in the agent's name; None
    when the agent is not in the room."""

    def __call__(
        self,
        tenant_id: str,
        agent_id: str,
        room_id: str,
        body: str,
        *,
        thread_root_id: str | None,
        client_txn_id: str,
    ) -> Awaitable[str | None]: ...


#: Bring one controller's bindings in line with the tables
#: (`management.bindings.reconcile_controller_bindings`), by tenant and controller.
Rebind = Callable[[str, str], Awaitable[None]]


@dataclass(frozen=True)
class _Owed:
    """A line the room is owed for a held message, read under its row's lock."""

    delivery_id: str
    agent_id: str
    room_id: str
    reply_thread_root: str | None
    machine_id: str | None
    cause: str
    text: str


@dataclass(frozen=True)
class SweepResult:
    done: int = 0
    expired: int = 0
    cancelled: int = 0


def _permanent(refusal: Exception) -> bool:
    """A refusal no retry can change: a frozen or archived room, or another
    of Switch's own refusals of a post. Not the built-in `PermissionError`,
    which can be a file or a socket's."""
    return isinstance(refusal, RoomReadOnly) or (
        isinstance(refusal, PermissionError)
        and type(refusal).__module__.startswith("switch_core.")
    )


class WakeDeliverySweeper:
    """Settles held messages: taken, or told about once they are overdue.

    Runs in every process. Each row is decided under its own lock (`SKIP
    LOCKED`, in a short transaction that posts nothing) and in a savepoint of
    its own, so one row that fails can't stop the others; the room's line is
    keyed per row, so processes never double up, and any one of them carries
    on when another stops."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        presence: ControllerPresence,
        post_as_agent: PostAsAgent,
        keyed_id_key: Callable[[], KeyedIdKey | None],
        rebind: Rebind,
        interval_seconds: float,
    ) -> None:
        self._session_factory = session_factory
        self._presence = presence
        self._post_as_agent = post_as_agent
        self._keyed_id_key = keyed_id_key
        self._rebind = rebind
        self._interval = interval_seconds
        # (agent id, controller id) -> when this process first saw the agent
        # placed on the box and not bound while its controller was here.
        self._unbound_since: dict[tuple[str, str], float] = {}
        # The agents whose held message timed out on each box (by machine
        # id), as this process raised A21 for them: A21 clears once each of
        # them takes a message, not when another agent on the box does.
        self._timed_out: dict[str, set[str]] = {}
        # Pairs whose paging line was logged, so it is logged once a spell.
        self._unbound_logged: set[tuple[str, str]] = set()
        self._next_unbound_check = 0.0

    async def run_forever(self) -> None:
        # Spread out, so processes started together don't sweep together.
        await asyncio.sleep(random.random() * self._interval)
        while True:
            try:
                await self.sweep_once(datetime.now(UTC))
                if time.monotonic() >= self._next_unbound_check:
                    self._next_unbound_check = time.monotonic() + UNBOUND_CHECK_SECONDS
                    await self.check_unbound(datetime.now(UTC))
            except Exception:
                logger.exception("Settling held messages for waking devices failed")
            await asyncio.sleep(self._interval)

    async def sweep_once(self, now: datetime) -> SweepResult:
        totals = SweepResult()
        for tenant_id in await tenants_with_wake_deliveries_open(self._session_factory):
            try:
                result = await self._sweep_tenant(tenant_id, now)
            except Exception:
                logger.exception(
                    "Settling held messages failed for tenant %s", tenant_id
                )
                continue
            totals = SweepResult(
                done=totals.done + result.done,
                expired=totals.expired + result.expired,
                cancelled=totals.cancelled + result.cancelled,
            )
        return totals

    async def _notice_for(
        self, session: AsyncSession, tenant_id: str, row: WakeDelivery
    ) -> str:
        """Why the agent couldn't get to it, as far as Core can tell: the
        device's own stop line when it was paused, turned off or stopped
        while the message waited, else what happened to the wake."""
        stop = await _undeliverable(session, row)
        if stop is not None and stop.line is not None:
            return stop.line
        machine = (
            await session.get(CloudMachine, row.machine_id)
            if row.machine_id is not None
            else None
        )
        binding = self._presence.binding(row.agent_id)
        name = binding.controller_name if binding is not None else "Switch Cloud"
        if machine is not None:
            if admin_stopped(machine):
                return _cloud_machine_admin_stopped_message(name)
            blocked = await block_reason_in(session, machine.owner_id, tenant_id)
            if blocked is not None:
                return _hosted_block_message(blocked.value, None)
            if owner_stopped(machine):
                return _cloud_machine_stopped_message(name, None)
        if row.delivered_at is not None:
            return NOTICE_NOT_STARTED_YET
        if binding is None or binding.controller_id != row.controller_id:
            return NOTICE_GENERIC
        if self._presence.is_connected(binding.controller_id):
            return NOTICE_AGENT_DIDNT_CONNECT
        return NOTICE_DEVICE_DIDNT_START

    async def _overdue(
        self, session: AsyncSession, row: WakeDelivery, now: datetime
    ) -> bool:
        """A message sent to the agent has its own grace from when it was
        sent; one not yet sent counts from when it was held, longer while
        the box waits for room."""
        if row.delivered_at is not None:
            return now >= row.delivered_at + WAKE_DELIVERY_TIMEOUT
        if row.due_at > now:
            return False
        if row.machine_id is None or now >= row.created_at + WAKE_ROOM_TIMEOUT:
            return True
        machine = await session.get(CloudMachine, row.machine_id)
        return machine is None or not waiting_for_room(machine)

    async def _drop_too_old(self, tenant_id: str, now: datetime) -> int:
        """Delete every open row held past `MAX_OPEN_AGE`, on its own, first,
        so nothing later in the pass can keep one: with its own event unless
        it was sent."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            rows = (
                await session.scalars(
                    select(WakeDelivery)
                    .where(
                        WakeDelivery.state.in_(OPEN_STATES),
                        WakeDelivery.created_at <= now - MAX_OPEN_AGE,
                    )
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for row in rows:
                logger.error(
                    "A message held while a cloud device woke stayed open past "
                    "%s (agent %s, delivery %s, state %s); deleted",
                    MAX_OPEN_AGE,
                    row.agent_id,
                    row.id,
                    row.state,
                )
                if row.delivered_at is None:
                    await _drop_own_event(session, row)
                await _settle(session, row, "cancelled")
            await session.commit()
        return len(rows)

    async def _sweep_tenant(self, tenant_id: str, now: datetime) -> SweepResult:
        owed: list[_Owed] = []
        taken_on: set[tuple[str, str]] = set()
        try:
            cancelled = await self._drop_too_old(tenant_id, now)
        except Exception:
            logger.exception(
                "Deleting held messages past their maximum age failed for tenant "
                "%s; the rest of its pass goes on",
                tenant_id,
            )
            cancelled = 0
        done = 0
        async with tenant_session(self._session_factory, tenant_id) as session:
            rows = (
                await session.scalars(
                    select(WakeDelivery)
                    .where(WakeDelivery.state.in_(OPEN_STATES))
                    .order_by(WakeDelivery.created_at)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for row in rows:
                row_id = row.id
                try:
                    async with session.begin_nested():
                        outcome = await self._decide(session, tenant_id, row, now)
                except Exception:
                    logger.exception(
                        "A held message couldn't be settled (delivery %s); the "
                        "rest of the workspace's are",
                        row_id,
                    )
                    continue
                if outcome == "done":
                    done += 1
                    if row.machine_id is not None:
                        taken_on.add((row.machine_id, row.agent_id))
                elif outcome == "cancelled":
                    cancelled += 1
                elif outcome is not None:
                    owed.append(self._owed(row, outcome))
            await session.commit()
        for machine_id, agent_id in taken_on:
            await self._agents_took(tenant_id, machine_id, {agent_id}, now)
        for line in owed:
            await self._tell_room(tenant_id, line, now)
        return SweepResult(done=done, expired=len(owed), cancelled=cancelled)

    async def _decide(
        self, session: AsyncSession, tenant_id: str, row: WakeDelivery, now: datetime
    ) -> str | None:
        """One row: `done`, `cancelled`, the line the room is owed, or None
        to leave it for now."""
        sent = row.delivered_at is not None
        if row.state == "notifying":
            # Its line was owed by a pass that didn't finish: posted again
            # under the same key, which posts nothing twice.
            return await self._notice_for(session, tenant_id, row)
        if (stop := await _undeliverable(session, row)) is not None:
            if await _stop(session, row, stop):
                assert stop.line is not None
                return stop.line
            return "cancelled"
        if await _taken(session, row, sent=sent):
            await _settle(session, row, "done")
            return "done"
        if not sent and await _own_event_seq(session, row) is None:
            # Never sent, and nothing left to send: the agent left the room
            # or the message was deleted.
            await _settle(session, row, "cancelled")
            return "cancelled"
        if await self._overdue(session, row, now):
            text = await self._notice_for(session, tenant_id, row)
            if not sent:
                # Never delivered late once the room is told. One already
                # sent is left alone: it may yet be answered once.
                await _drop_own_event(session, row)
            row.state = "notifying"
            return text
        return None

    @staticmethod
    def _owed(row: WakeDelivery, text: str) -> _Owed:
        return _Owed(
            delivery_id=row.id,
            agent_id=row.agent_id,
            room_id=row.room_id,
            reply_thread_root=row.reply_thread_root,
            machine_id=row.machine_id,
            cause=row.cause,
            text=text,
        )

    async def _tell_room(self, tenant_id: str, line: _Owed, now: datetime) -> None:
        """Post the line, then delete the row. A post that fails leaves the
        row `notifying`, and the next pass posts it under the same key; one
        refused for good settles it."""
        try:
            event_id = await self._post_as_agent(
                tenant_id,
                line.agent_id,
                line.room_id,
                line.text,
                thread_root_id=line.reply_thread_root,
                client_txn_id=notice_key(line.delivery_id),
            )
        except Exception as refused:
            if not _permanent(refused):
                logger.exception(
                    "Could not tell room %s that agent %s didn't get to a held "
                    "message (delivery %s); trying again next pass",
                    line.room_id,
                    line.agent_id,
                    line.delivery_id,
                )
                return
            logger.warning(
                "Room %s refused the line that agent %s didn't get to a held "
                "message (delivery %s): %s; settled without it",
                line.room_id,
                line.agent_id,
                line.delivery_id,
                type(refused).__name__,
            )
            await self._delete(tenant_id, line.delivery_id)
            _count("cancelled", line.cause)
            return
        await self._delete(tenant_id, line.delivery_id)
        _count("expired", line.cause)
        box = await self._box_id(tenant_id, line.machine_id)
        # Fields as key=value, for a monitor that counts distinct boxes.
        logger.error(
            "%s box=%s agent=%s delivery=%s room_told=%s",
            TIMEOUT_ALERT_WORDS,
            box or "none",
            line.agent_id,
            line.delivery_id,
            "yes" if event_id is not None else "no",
        )
        if line.machine_id is not None:
            self._timed_out.setdefault(line.machine_id, set()).add(line.agent_id)
            await self._alert(
                Condition.WAKE_DELIVERY_TIMEOUT,
                tenant_id,
                line.machine_id,
                raised=True,
                now=now,
            )

    async def _agents_took(
        self, tenant_id: str, machine_id: str, agent_ids: set[str], now: datetime
    ) -> None:
        """These agents on the box took a message: A21 clears once every agent
        it was raised for here has. A process that didn't raise it (another
        replica, or this one before a restart) has no such record, and clears
        it on any agent of the box taking a message, as before."""
        waiting = self._timed_out.get(machine_id)
        if waiting is not None:
            waiting -= agent_ids
            if waiting:
                return
            del self._timed_out[machine_id]
        await self._alert(
            Condition.WAKE_DELIVERY_TIMEOUT,
            tenant_id,
            machine_id,
            raised=False,
            now=now,
        )

    async def _delete(self, tenant_id: str, delivery_id: str) -> None:
        async with tenant_session(self._session_factory, tenant_id) as session:
            await session.execute(
                delete(WakeDelivery).where(
                    WakeDelivery.id == delivery_id,
                    WakeDelivery.state == "notifying",
                )
            )
            await session.commit()

    async def _box_id(self, tenant_id: str, machine_id: str | None) -> str | None:
        """The box's keyed id, the only way an alert or a paging line names it,
        read in the workspace's own session."""
        key = self._keyed_id_key()
        if key is None or machine_id is None:
            return None
        async with tenant_session(self._session_factory, tenant_id) as session:
            machine = await session.get(CloudMachine, machine_id)
        return None if machine is None else box_keyed_id(key, machine)

    async def _alert(
        self,
        condition: Condition,
        tenant_id: str,
        machine_id: str,
        *,
        raised: bool,
        now: datetime,
    ) -> None:
        """A21 or A22 for the box, by its keyed id only. Not written without
        the key, which is said when one was due."""
        box = await self._box_id(tenant_id, machine_id)
        if box is None:
            if raised and self._keyed_id_key() is None:
                logger.error(
                    "An alert about a cloud device was due, but no keyed-id key "
                    "is loaded to name the box"
                )
            return
        try:
            await apply_alert(
                self._session_factory,
                Verdict(condition, box, raised, 1 if raised else None),
                now,
            )
        except Exception:
            logger.exception("An alert about a cloud device wasn't written")

    # ── Placed but not bound ──────────────────────────────────────────────────

    async def _placed_unbound(
        self, held: dict[str, list[str]]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        """(agent, controller) -> (tenant, machine) for every agent placed,
        running and not suspended or turned off, on a box controller held
        here, that isn't bound to that controller. One query per workspace."""
        unbound: dict[tuple[str, str], tuple[str, str]] = {}
        for tenant_id, controller_ids in held.items():
            async with tenant_session(self._session_factory, tenant_id) as session:
                placed = (
                    await session.execute(
                        select(
                            AgentDefinition.agent_id,
                            AgentDefinition.controller_id,
                            MachineWorkspace.machine_id,
                        )
                        .join(
                            MachineWorkspace,
                            MachineWorkspace.controller_id
                            == AgentDefinition.controller_id,
                        )
                        .join(Agent, Agent.id == AgentDefinition.agent_id)
                        .outerjoin(
                            TenantMember,
                            and_(
                                TenantMember.tenant_id == tenant_id,
                                TenantMember.user_id == AgentDefinition.owner_id,
                            ),
                        )
                        .where(
                            AgentDefinition.controller_id.in_(controller_ids),
                            AgentDefinition.desired_state == "running",
                            Agent.suspended_at.is_(None),
                            TenantMember.hosted_enabled.is_not(False),
                        )
                    )
                ).all()
            for agent_id, controller_id, machine_id in placed:
                binding = self._presence.binding(agent_id)
                if binding is None or binding.controller_id != controller_id:
                    unbound[(agent_id, controller_id)] = (tenant_id, machine_id)
        return unbound

    async def check_unbound(self, now: datetime) -> list[tuple[str, str]]:
        """For each box controller this process holds a live connection for,
        the agents placed on it (running, not suspended or turned off) that
        aren't bound to it.

        A pair found unbound is first healed: its controller's bindings are
        read again (`rebind`, what a lost signal would have done). One still
        unbound at a later check, `UNBOUND_ALERT_AFTER` after it was first
        seen, logs the paging line once and raises A22. A22 is cleared for
        every box held here with no agent left unbound, whichever process
        raised it; A21 for a box held here once every agent this process raised
        it for has started a turn since. Returns the pairs overdue now."""
        clock = time.monotonic()
        held: dict[str, list[str]] = {}
        for conn in self._presence.held_connections():
            if conn.closure is None and conn.stream_attached:
                held.setdefault(conn.tenant_id, []).append(conn.controller_id)
        unbound = await self._placed_unbound(held)
        fresh = {
            (tenant_id, controller_id)
            for (agent_id, controller_id), (tenant_id, _m) in unbound.items()
            if (agent_id, controller_id) not in self._unbound_since
        }
        if fresh:
            for tenant_id, controller_id in sorted(fresh):
                try:
                    await self._rebind(tenant_id, controller_id)
                except Exception:
                    logger.exception(
                        "Reading controller %s's bindings again failed", controller_id
                    )
            unbound = await self._placed_unbound(held)
        for pair in set(self._unbound_since) - set(unbound):
            del self._unbound_since[pair]
        overdue: list[tuple[str, str]] = []
        for pair in unbound:
            if pair not in self._unbound_since:
                self._unbound_since[pair] = clock
            elif (
                clock - self._unbound_since[pair] >= UNBOUND_ALERT_AFTER.total_seconds()
            ):
                overdue.append(pair)
        for pair in self._unbound_logged - set(overdue):
            self._unbound_logged.discard(pair)
            logger.warning(
                "Agent %s is bound to controller %s again, or no longer placed there",
                *pair,
            )
        boxes_overdue = {unbound[pair] for pair in overdue}
        for agent_id, controller_id in overdue:
            if (agent_id, controller_id) in self._unbound_logged:
                continue
            self._unbound_logged.add((agent_id, controller_id))
            tenant_id, machine_id = unbound[(agent_id, controller_id)]
            box = await self._box_id(tenant_id, machine_id)
            logger.error(
                "%s box=%s controller=%s agent=%s",
                UNBOUND_ALERT_WORDS,
                box or "none",
                controller_id,
                agent_id,
            )
        for tenant_id, machine_id in boxes_overdue:
            await self._alert(
                Condition.AGENT_NOT_BOUND, tenant_id, machine_id, raised=True, now=now
            )
        await self._clear_settled_alerts(held, {m for _t, m in unbound.values()}, now)
        return overdue

    async def _clear_settled_alerts(
        self, held: dict[str, list[str]], boxes_unbound: set[str], now: datetime
    ) -> None:
        """Clear A22 for the boxes held here with no agent left unbound, and
        A21 for those whose timed-out agents have all started a turn since."""
        key = self._keyed_id_key()
        if key is None or not held:
            return
        with no_tenant():
            async with self._session_factory() as session:
                open_now = await open_alerts(
                    session,
                    [Condition.WAKE_DELIVERY_TIMEOUT, Condition.AGENT_NOT_BOUND],
                )
        if not open_now:
            return
        boxes: dict[str, tuple[str, str, str]] = {}
        for tenant_id, controller_ids in held.items():
            async with tenant_session(self._session_factory, tenant_id) as session:
                for machine_id, controller_id in (
                    await session.execute(
                        select(
                            MachineWorkspace.machine_id, MachineWorkspace.controller_id
                        ).where(MachineWorkspace.controller_id.in_(controller_ids))
                    )
                ).all():
                    machine = await session.get(CloudMachine, machine_id)
                    if machine is not None:
                        boxes[box_keyed_id(key, machine)] = (
                            tenant_id,
                            machine_id,
                            controller_id,
                        )
        for alert in open_now:
            found = boxes.get(alert.target_id)
            if found is None:
                continue
            tenant_id, machine_id, controller_id = found
            if alert.condition is Condition.AGENT_NOT_BOUND:
                if machine_id not in boxes_unbound:
                    await self._alert(
                        Condition.AGENT_NOT_BOUND,
                        tenant_id,
                        machine_id,
                        raised=False,
                        now=now,
                    )
                continue
            # The agents it was raised for, when this process raised it;
            # otherwise (another replica, or before a restart) any agent of
            # the box starting a turn clears it.
            waiting = self._timed_out.get(machine_id)
            agents = (
                AgentSessionActivityItem.agent_id.in_(sorted(waiting))
                if waiting
                else AgentSessionActivityItem.agent_id.in_(
                    select(AgentDefinition.agent_id).where(
                        AgentDefinition.controller_id == controller_id
                    )
                )
            )
            async with tenant_session(self._session_factory, tenant_id) as session:
                started = await session.scalar(
                    select(
                        exists().where(
                            AgentSessionActivityItem.item_id == TURN_ITEM_ID,
                            AgentSessionActivityItem.created_at > alert.raised_at,
                            agents,
                        )
                    )
                )
            if started:
                await self._agents_took(tenant_id, machine_id, set(waiting or ()), now)

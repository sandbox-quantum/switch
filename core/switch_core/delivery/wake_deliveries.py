"""Messages held for an agent whose cloud device is waking.

A message to an agent on a Switch Cloud box that is asleep, starting or
reconnecting wakes the box, and the room is told "I'll pick this up as soon
as it's back". The message is already the agent's own event in
`agent_events`; what could go wrong is the agent never being sent it. A
controller stream attaches each agent from a cursor (`controller_stream.py`),
and an agent attached at its head, which is what happens to one the
controller didn't name when it connected or one bound to it afterwards,
starts just past the message. A controller's relay also drops anything
numbered at or below what it has already seen, so sending the same number
again later doesn't help.

So the promise is kept in three places, each with a row of `wake_deliveries`
saying the message is owed:

- **Held** (`record_held`): the recipient that posted the waking line records
  it, once per message, after the message has committed. That is the only
  cost on the message path, and only for an agent whose box is not live.
- **Delivered** (`deliver_on_attach`): whenever a controller stream attaches
  the agent, on whichever Core process holds it, before anything is sent.
  Every pending message numbered above the cursor is sent by that stream as
  it is. If any is at or below it, all the pending ones are moved to the
  agent's head, oldest first (`EventBuffer.requeue_at_head`), so the stream
  sends them in order and the relay takes them as new. Nothing above the
  cursor has been sent when this runs, so moving one sends it once. The rows
  are locked (`FOR UPDATE SKIP LOCKED`) for the decision, so two processes
  attaching the same agent never both move it. A Core restart loses nothing:
  the rows are in Postgres, and the stream that attaches after it delivers.
- **Settled** (`WakeDeliverySweeper`): every few seconds, in every process,
  for the workspaces with a row open. A message the agent started a turn on,
  or answered after, is `done`. One still not taken `WAKE_DELIVERY_TIMEOUT`
  after it was held gets one plain line in the room, as the agent, saying
  why where it can tell, and its own event is deleted with the row's change,
  so it is never delivered late after the room was told to send it again
  (`expired`). The line is keyed per row, so a retry, or two processes,
  post it once. The team's alert A21 names the box and clears once a later
  message on it is taken.

Nothing is delivered, or said, for a person who has since left the room
(or whose account went, which takes the row with it), for an agent no
longer in the room (its own events went with it), or for a deleted message.
An agent on its owner's own computer, or on a cloud machine of the first
kind, is never held here: their behaviour is as it was.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from switch_core.clients.admin_messages import AUTO_REPLY_FLAG, SAID_FOR_AGENT_FLAG
from switch_core.db.models import (
    Agent,
    AgentEventRow,
    AgentSessionActivityItem,
    Client,
    ClientRoom,
    CloudMachine,
    Message,
    WakeDelivery,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.db.tenant_lookup import tenants_with_wake_deliveries_open
from switch_core.observability.catalogue import WAKE_DELIVERIES
from switch_core.observability.metrics import metrics
from switch_core.tenant_context import no_tenant
from switch_core.visibility.alerts import Condition, Verdict, apply_alert
from switch_core.visibility.box_identity import box_keyed_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.bridges.agent.protocol.controller_presence import (
        ControllerPresence,
    )
    from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
    from switch_core.visibility.keyed_id import KeyedIdKey

logger = logging.getLogger(__name__)

#: How long a held message may wait for its agent to start on it before the
#: room is told. A box is back in well under a minute, and its agent starts a
#: turn seconds after that.
WAKE_DELIVERY_TIMEOUT = timedelta(minutes=2)
#: How often the sweep looks, in every process.
SWEEP_INTERVAL_SECONDS = 5.0
#: How long a settled row is kept, for whoever looks into what happened.
KEEP_SETTLED = timedelta(days=1)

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
NOTICE_DIDNT_START_ON_IT = (
    "Sorry, I couldn't get to your message. I didn't start on it in time. "
    "Please send it again."
)
NOTICE_GENERIC = "Sorry, I couldn't get to your message. Please send it again."


def notice_key(delivery_id: str) -> str:
    """The sender's key the room's line for a held message is posted under."""
    return f"wake-timeout:{delivery_id}"


def _count(outcome: str, cause: str) -> None:
    metrics().increment(WAKE_DELIVERIES, {"outcome": outcome, "cause": cause})


# ── Held ─────────────────────────────────────────────────────────────────────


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
) -> None:
    """Record that the message is owed to the agent. Once per message: a
    second record of the same one changes nothing. The person who sent it is
    kept only while they are a member of the room, which is what later
    stops a delivery, or a line, for someone who has left it."""
    async with tenant_session(session_factory, tenant_id) as session:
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
    if inserted is not None:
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


async def _taken(session: AsyncSession, row: WakeDelivery) -> bool:
    """Whether the agent has the message in hand: a turn or a queued message
    names it, it started a turn in the room since it was held that names no
    message (a host from before turns said which message they answer), or it
    said something in the room after it, other than what Switch says in its
    name."""
    started = await session.scalar(
        select(
            exists().where(
                AgentSessionActivityItem.agent_id == row.agent_id,
                or_(
                    AgentSessionActivityItem.message_id == row.message_key,
                    and_(
                        AgentSessionActivityItem.item_id == TURN_ITEM_ID,
                        AgentSessionActivityItem.message_id.is_(None),
                        AgentSessionActivityItem.room_id == row.room_id,
                        AgentSessionActivityItem.created_at >= row.created_at,
                    ),
                ),
            )
        )
    )
    if started:
        return True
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


def _settle(row: WakeDelivery, state: str, now: datetime) -> None:
    row.state = state
    row.settled_at = now
    _count(state, row.cause)


# ── Delivered ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WakeDeliveries:
    """What a controller stream asks when it attaches an agent
    (`controller_stream._attach_arrivals`)."""

    session_factory: async_sessionmaker[AsyncSession]
    buffer: EventBuffer

    async def deliver_on_attach(
        self, tenant_id: str, agent_id: str, cursor: int
    ) -> None:
        """Make sure the stream attaching `agent_id` at `cursor` sends every
        message held for it, oldest first, once (see the module's doc).
        Called before the stream sends the agent anything."""
        now = datetime.now(UTC)
        moved: list[int] = []
        async with tenant_session(self.session_factory, tenant_id) as session:
            rows = (
                await session.scalars(
                    select(WakeDelivery)
                    .where(
                        WakeDelivery.agent_id == agent_id,
                        WakeDelivery.state == "pending",
                    )
                    .order_by(WakeDelivery.created_at, WakeDelivery.room_seq)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            if not rows:
                return
            owed: list[tuple[WakeDelivery, int]] = []
            for row in rows:
                if await _sender_left(session, row):
                    _settle(row, "cancelled", now)
                    continue
                seq = await _own_event_seq(session, row)
                if seq is None:
                    _settle(row, "cancelled", now)
                elif await _taken(session, row):
                    _settle(row, "done", now)
                else:
                    owed.append((row, seq))
            skipped = any(seq <= cursor for _row, seq in owed)
            for row, seq in sorted(owed, key=lambda pair: pair[1]):
                if not skipped:
                    row.state = "delivered"
                    row.delivered_at = now
                    _count("delivered", row.cause)
                    continue
                new_seq = await self.buffer.requeue_at_head(
                    session, tenant_id=tenant_id, agent_id=agent_id, seq=seq
                )
                if new_seq is None:
                    _settle(row, "cancelled", now)
                    continue
                row.state = "delivered"
                row.delivered_at = now
                row.delivered_seq = new_seq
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


class WakeDeliverySweeper:
    """Settles held messages: taken, or told about once they are overdue.

    Runs in every process. Each row is decided under its own lock (`SKIP
    LOCKED`), and the room's line is keyed per row, so processes never
    double up; any one of them carries on when another stops."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        presence: ControllerPresence,
        post_as_agent: PostAsAgent,
        keyed_id_key: Callable[[], KeyedIdKey | None],
        interval_seconds: float,
    ) -> None:
        self._session_factory = session_factory
        self._presence = presence
        self._post_as_agent = post_as_agent
        self._keyed_id_key = keyed_id_key
        self._interval = interval_seconds

    async def run_forever(self) -> None:
        # Spread out, so processes started together don't sweep together.
        await asyncio.sleep(random.random() * self._interval)
        while True:
            try:
                await self.sweep_once(datetime.now(UTC))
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

    def _notice_for(self, row: WakeDelivery) -> str:
        """Why the agent couldn't get to it, as far as Core can tell."""
        if row.delivered_at is not None:
            return NOTICE_DIDNT_START_ON_IT
        binding = self._presence.binding(row.agent_id)
        if binding is None or binding.controller_id != row.controller_id:
            return NOTICE_GENERIC
        if self._presence.is_connected(binding.controller_id):
            return NOTICE_AGENT_DIDNT_CONNECT
        return NOTICE_DEVICE_DIDNT_START

    async def _sweep_tenant(self, tenant_id: str, now: datetime) -> SweepResult:
        owed: list[_Owed] = []
        taken_on: set[str] = set()
        done = cancelled = 0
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
                if row.state == "notifying":
                    # Its line was owed by a pass that didn't finish: posted
                    # again under the same key, which posts nothing twice.
                    owed.append(self._owed(row, self._notice_for(row)))
                    continue
                if await _sender_left(session, row):
                    _settle(row, "cancelled", now)
                    cancelled += 1
                elif await _taken(session, row):
                    _settle(row, "done", now)
                    done += 1
                    if row.machine_id is not None:
                        taken_on.add(row.machine_id)
                elif await _own_event_seq(session, row) is None and (
                    row.state == "pending"
                ):
                    # Never sent, and nothing left to send: the agent left
                    # the room or the message was deleted.
                    _settle(row, "cancelled", now)
                    cancelled += 1
                elif row.due_at <= now:
                    text = self._notice_for(row)
                    await session.execute(
                        delete(AgentEventRow).where(
                            AgentEventRow.agent_id == row.agent_id,
                            AgentEventRow.message_key == row.message_key,
                            AgentEventRow.room_id == row.room_id,
                        )
                    )
                    row.state = "notifying"
                    owed.append(self._owed(row, text))
            await session.execute(
                delete(WakeDelivery).where(
                    WakeDelivery.state.not_in(OPEN_STATES),
                    WakeDelivery.settled_at < now - KEEP_SETTLED,
                )
            )
            await session.commit()
        for machine_id in taken_on:
            await self._alert(machine_id, raised=False, now=now)
        for line in owed:
            await self._tell_room(tenant_id, line, now)
        return SweepResult(done=done, expired=len(owed), cancelled=cancelled)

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
        """Post the line, then mark the row expired. A post that fails leaves
        the row `notifying`, and the next pass posts it under the same key."""
        try:
            event_id = await self._post_as_agent(
                tenant_id,
                line.agent_id,
                line.room_id,
                line.text,
                thread_root_id=line.reply_thread_root,
                client_txn_id=notice_key(line.delivery_id),
            )
        except Exception:
            logger.exception(
                "Could not tell room %s that agent %s didn't get to a held "
                "message (delivery %s); trying again next pass",
                line.room_id,
                line.agent_id,
                line.delivery_id,
            )
            return
        async with tenant_session(self._session_factory, tenant_id) as session:
            await session.execute(
                update(WakeDelivery)
                .where(
                    WakeDelivery.id == line.delivery_id,
                    WakeDelivery.state == "notifying",
                )
                .values(state="expired", settled_at=now)
            )
            await session.commit()
        _count("expired", line.cause)
        logger.warning(
            "Agent %s didn't get to a message held while its cloud device "
            "woke (delivery %s); %s",
            line.agent_id,
            line.delivery_id,
            "the room was told"
            if event_id is not None
            else "the agent is no longer in the room, so nothing was said",
        )
        if line.machine_id is not None:
            await self._alert(line.machine_id, raised=True, now=now)

    async def _alert(self, machine_id: str, *, raised: bool, now: datetime) -> None:
        """A21 for the box, by its keyed id only. Not written without the
        key, which is said once per pass that needed it."""
        key = self._keyed_id_key()
        if key is None:
            if raised:
                logger.error(
                    "A held message wasn't taken on a cloud device, but no "
                    "keyed-id key is loaded to name the box in an alert"
                )
            return
        with no_tenant():
            async with self._session_factory() as session:
                machine = await session.get(CloudMachine, machine_id)
        if machine is None:
            return
        try:
            await apply_alert(
                self._session_factory,
                Verdict(
                    Condition.WAKE_DELIVERY_TIMEOUT,
                    box_keyed_id(key, machine),
                    raised,
                    1 if raised else None,
                ),
                now,
            )
        except Exception:
            logger.exception("The held-message alert for a box wasn't written")

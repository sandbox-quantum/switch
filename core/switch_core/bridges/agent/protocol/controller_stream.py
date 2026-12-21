"""One stream per agent controller, sent on its socket
(`/v1/controllers/{id}/connection/ws`).

A read-side merge over the per-agent `EventBuffer`: every agent bound to the
controller is read from its own cursor, with nothing filtered (the controller
filters for each of its agents locally), and its events are written tagged
with the agent. There is no buffer per controller. Bindings that change while
the stream is open attach and detach agents on it live.

Frames carry `agent_id` wherever they are about one agent, and the agent's own
sequence where there is one. Each wraps the payload today's per-agent stream
would have written, unchanged, so the controller's local relay can hand each
of its agents' watchers exactly the stream it would have had from Switch:

- `connection_state`: first, and the stream's own.
- `agent.attached {agent_id, from_seq, rooms}`: the agent's events follow from
  `from_seq`.
- `agent.event {agent_id, seq, event}`: `event` is today's domain event data,
  `sequence` and `missed` included.
- `agent.gap {agent_id, from_sequence, resumed_at, rooms, all_rooms, reason}`.
- `agent.session_command {agent_id, room_id, command}`: an in-room command
  (`!reset`, `!compact`, `!interrupt`, a Stop press) for the session working in
  `room_id`, which the controller routes. `command` is today's frame.
- `agent.warm {agent_id, room_id}`: a chat with the agent was just created
  or reopened as `room_id`; start the session a message there would start. A
  hint only.
- `agent.approval_outcome {agent_id, outcome}`.
- `agent.rooms {agent_id, rooms}`: its room membership changed.
- `agent.detached {agent_id, reason}`: `unassigned` or `deleted`.
- The management nudges, passed through as they come: `assignment.changed`,
  `operation.pending`, and `credential.revoked`, which ends the stream.
- `evicted {code, reason}`: the stream ends. `taken_over` is terminal for the
  client that receives it; the rest are recovered by opening again.

Frames are `{"event", "data"}` dicts, which the socket sends as JSON. When
nothing has happened for the idle interval the stream yields `IDLE`, which is
not sent: it only lets the loop look at the connection again.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from switch_core.bridges.agent.protocol.controller_presence import (
    DETACH_UNASSIGNED,
    ControllerConnection,
    ControllerPresence,
)
from switch_core.bridges.agent.protocol.event_buffer import (
    CursorExpiredError,
    EventBuffer,
    transient_failure,
)
from switch_core.bridges.agent.protocol.liveness import TAKEN_OVER, Closure
from switch_core.tenant_context import current_tenant_id

if TYPE_CHECKING:
    from switch_core.session_activity.outcomes import ApprovalOutcomes, Outcome

logger = logging.getLogger(__name__)

IDLE_INTERVAL_SECONDS = 15.0
CATCH_UP_BATCH = 200

# A pass whose database work fails because the connection or the pool did is
# tried again after a wait that doubles from the first to the most, jittered,
# rather than ending the stream: ending it closes the controller's socket, and
# every agent on it reconnects, which costs more of what was short. A pass
# still failing after the last is given up on, and the socket closes.
PASS_RETRY_FIRST_SECONDS = 0.5
PASS_RETRY_MOST_SECONDS = 5.0
PASS_RETRY_GIVE_UP_SECONDS = 60.0

ControllerFrame = dict[str, Any]
# Yielded when nothing happened for the idle interval; never sent.
IDLE: ControllerFrame = {"event": "idle", "data": {}}

# The nudge after which nothing more is written: the controller stops every
# agent on it and exits.
CREDENTIAL_REVOKED = "credential.revoked"


class HeldMessages(Protocol):
    """Messages held for an agent while its cloud device woke
    (`delivery/wake_deliveries.WakeDeliveries`)."""

    async def deliver_on_attach(
        self, tenant_id: str, agent_id: str, cursor: int
    ) -> dict[int, str]: ...

    async def mark_sent(self, tenant_id: str, delivery_id: str) -> None: ...


class ControllerNudges(Protocol):
    """Management's pending signals for one open stream, opaque to Core."""

    @property
    def wake(self) -> asyncio.Event: ...

    def drain(self) -> list[tuple[str, dict[str, Any]]]: ...

    def close(self) -> None: ...


def frame(event: str, data: dict[str, Any]) -> ControllerFrame:
    return {"event": event, "data": data}


@dataclass
class _Attached:
    """One agent on the stream: where its delivery has reached."""

    agent_id: str
    reader_id: str
    cursor: int
    outcomes: dict[tuple[str, str], Outcome] = field(default_factory=dict)
    resync: bool = False
    unsubscribe: Callable[[], None] | None = None
    # Rooms this stream has already passed to `EventBuffer.ensure_counting`,
    # which gives the agent an unread-count baseline for the room in
    # `agent_room_reads`. Each delivery pass calls it only for rooms not in
    # this set, so it does not write to the database for every room each time.
    counted: set[str] = field(default_factory=set)
    # Held messages this stream owes the agent, by the number it sends each
    # under: marked delivered once sent (`HeldMessages.mark_sent`).
    held: dict[int, str] = field(default_factory=dict)


def _retry_wait(failures: int) -> float:
    """Seconds to wait before trying a pass again after its `failures`-th
    failure in a row. Jittered, so the streams that failed together do not
    all try again together."""
    most = min(
        PASS_RETRY_FIRST_SECONDS * 2.0 ** (failures - 1), PASS_RETRY_MOST_SECONDS
    )
    return most * (0.5 + random.random() / 2)


def _eviction(closure: Closure) -> dict[str, Any]:
    return {"code": closure.code, "reason": closure.message}


def controller_event_stream(
    *,
    conn: ControllerConnection,
    stream_token: int,
    presence: ControllerPresence,
    buffer: EventBuffer,
    approvals: ApprovalOutcomes | None,
    nudges: ControllerNudges,
    opening: dict[str, Any],
    rooms_of: Callable[[str], Awaitable[set[str]]],
    held: HeldMessages,
    idle_seconds: float,
) -> AsyncGenerator[ControllerFrame]:
    """The stream for an open controller connection whose stream was just
    attached as `stream_token`. Takes ownership of `nudges` and closes it."""
    return _ControllerStream(
        conn=conn,
        stream_token=stream_token,
        presence=presence,
        buffer=buffer,
        approvals=approvals,
        nudges=nudges,
        rooms_of=rooms_of,
        held=held,
        idle_seconds=idle_seconds,
    ).run(opening)


class _ControllerStream:
    def __init__(
        self,
        *,
        conn: ControllerConnection,
        stream_token: int,
        presence: ControllerPresence,
        buffer: EventBuffer,
        approvals: ApprovalOutcomes | None,
        nudges: ControllerNudges,
        rooms_of: Callable[[str], Awaitable[set[str]]],
        held: HeldMessages,
        idle_seconds: float,
    ) -> None:
        self._conn = conn
        self._held = held
        self._token = stream_token
        self._presence = presence
        self._buffer = buffer
        self._approvals = approvals
        self._nudges = nudges
        self._rooms_of = rooms_of
        self._idle = idle_seconds
        self._tenant_id = current_tenant_id()
        if self._tenant_id is None:
            raise RuntimeError(
                "A controller stream runs inside its controller's tenant"
            )
        self._tenant: str = self._tenant_id
        self._attached: dict[str, _Attached] = {}
        # Rung with the doorbell of every attached agent (`EventBuffer.listen`),
        # so a wait is on this one event rather than on one per agent.
        self._bell = asyncio.Event()
        # Whether the next pass reads every head from the database rather
        # than taking the heads this process was told (`EventBuffer.heads`):
        # the first pass, and the pass after an idle interval with no wake,
        # which is when a notification lost without its connection dropping
        # is caught.
        self._fresh_heads = True

    async def run(self, opening: dict[str, Any]) -> AsyncGenerator[ControllerFrame]:
        conn = self._conn
        try:
            yield frame("connection_state", opening)
            # Since when, and how many times in a row, the pass has failed.
            failing_since: float | None = None
            failures = 0
            while True:
                for event, data in self._nudges.drain():
                    yield frame(event, data)
                    if event == CREDENTIAL_REVOKED:
                        return

                ending = self._ending()
                if ending is not None:
                    # A revocation closes the connection and nudges together;
                    # the controller acts on the nudge, so it goes first.
                    for event, data in self._nudges.drain():
                        yield frame(event, data)
                        if event == CREDENTIAL_REVOKED:
                            return
                    yield frame("evicted", _eviction(ending))
                    return

                for raw in self._detach_departed():
                    yield raw
                try:
                    async for raw in self._attach_arrivals():
                        yield raw

                    for agent_id in sorted(self._presence.take_rooms_changed(conn)):
                        if agent_id in self._attached:
                            yield frame(
                                "agent.rooms",
                                {
                                    "agent_id": agent_id,
                                    "rooms": sorted(self._presence.rooms(agent_id)),
                                },
                            )

                    for agent_id, command in self._presence.take_session_commands(conn):
                        origin = command.get("origin")
                        room_id = (
                            origin.get("roomId") if isinstance(origin, dict) else None
                        )
                        yield frame(
                            "agent.session_command",
                            {
                                "agent_id": agent_id,
                                "room_id": room_id,
                                "command": command,
                            },
                        )

                    for agent_id, room_id in self._presence.take_warms(conn):
                        yield frame(
                            "agent.warm", {"agent_id": agent_id, "room_id": room_id}
                        )

                    for raw in await self._owed_outcomes():
                        yield raw

                    # Cleared before the pass reads the heads, so an event
                    # added after that read rings the bell again and the wait
                    # below returns at once. The pass is then the only read of
                    # the heads, rather than the heads being read again after
                    # delivering and again before waiting.
                    self._bell.clear()
                    behind = False
                    for attached, head in await self._due():
                        for raw in await self._deliver(attached, head):
                            yield raw
                            await self._sent(attached, raw)
                        # A delivery stops at `CATCH_UP_BATCH` events or at a
                        # gap, and no doorbell rings for events already there.
                        behind = behind or attached.cursor < head
                except Exception as exc:
                    if not transient_failure(exc):
                        raise
                    now = time.monotonic()
                    if failing_since is None:
                        failing_since = now
                    failures += 1
                    if now - failing_since >= PASS_RETRY_GIVE_UP_SECONDS:
                        raise
                    self._note_failed_pass(exc, failures)
                    await asyncio.sleep(_retry_wait(failures))
                    continue
                failing_since, failures = None, 0
                if behind:
                    continue

                if not await self._wait():
                    self._fresh_heads = True
                    yield IDLE
        finally:
            for attached in self._attached.values():
                self._buffer.stop_listening(attached.agent_id, self._bell)
                if attached.unsubscribe is not None:
                    attached.unsubscribe()
            self._nudges.close()
            self._presence.detach_stream(conn, self._token)

    def _note_failed_pass(self, exc: Exception, failures: int) -> None:
        # The first failure in a row with its traceback, then every tenth.
        if failures == 1 or failures % 10 == 0:
            logger.warning(
                "[CONTROLLER] controller=%s connection=%s: a delivery pass "
                "failed (%s, %d in a row); trying it again rather than closing "
                "the socket",
                self._conn.controller_id,
                self._conn.id,
                type(exc).__name__,
                failures,
                exc_info=failures == 1,
            )

    def _ending(self) -> Closure | None:
        conn = self._conn
        if conn.closure is not None:
            return conn.closure
        if conn.stream_token != self._token:
            return TAKEN_OVER
        if not conn.is_live(time.monotonic()):
            logger.warning(
                "[CONTROLLER] controller=%s connection=%s beat lapsed — closing "
                "the stream rather than delivering to a controller nothing else "
                "considers live",
                conn.controller_id,
                conn.id,
            )
            self._presence.close_lapsed(conn)
            return conn.closure
        return None

    def _detach_departed(self) -> list[ControllerFrame]:
        conn = self._conn
        owed = self._presence.take_detached(conn)
        bound = self._presence.agents_of(conn.controller_id)
        frames: list[ControllerFrame] = []
        for agent_id in sorted(self._attached):
            if agent_id in bound and agent_id not in owed:
                continue
            attached = self._attached.pop(agent_id)
            self._buffer.stop_listening(agent_id, self._bell)
            # Bound here again later, it starts at its head: what it missed in
            # between was never this controller's.
            conn.resume_cursors.pop(agent_id, None)
            conn.sent_cursors.pop(agent_id, None)
            if attached.unsubscribe is not None:
                attached.unsubscribe()
            frames.append(
                frame(
                    "agent.detached",
                    {
                        "agent_id": agent_id,
                        "reason": owed.get(agent_id, DETACH_UNASSIGNED),
                    },
                )
            )
        return frames

    async def _attach_arrivals(self) -> AsyncIterator[ControllerFrame]:
        """Attach each agent newly bound to the controller, yielding its
        frames once it is. Nothing about an agent is kept until its reads and
        writes are done, so an agent whose pass fails part way is attached
        from the start by the next pass, its gap told then."""
        conn = self._conn
        for agent_id in sorted(
            self._presence.agents_of(conn.controller_id) - set(self._attached)
        ):
            binding = self._presence.binding(agent_id)
            if binding is None:
                continue
            mark = self._presence.room_mark()
            rooms = await self._rooms_of(agent_id)
            self._presence.rooms_read(agent_id, rooms, mark)
            head = await self._buffer.head(self._tenant, agent_id)
            requested = conn.resume_cursors.get(agent_id)
            cursor = head if requested is None else requested
            gaps: list[dict[str, Any]] = []
            if cursor > head:
                logger.warning(
                    "[CONTROLLER] controller=%s agent=%s resumed from cursor %s "
                    "but the buffer only reaches %s — treating as a restart",
                    conn.controller_id,
                    agent_id,
                    cursor,
                    head,
                )
                cursor = head
                gaps.append(
                    {
                        "agent_id": agent_id,
                        "from_sequence": head,
                        "resumed_at": head,
                        "rooms": sorted(rooms),
                        "all_rooms": True,
                        "reason": "the server restarted since your last connection; "
                        "sequence numbers have been reset and events from before "
                        "the restart are gone in every room — re-read room context",
                    }
                )
            try:
                await self._buffer.check_cursor(self._tenant, agent_id, cursor)
            except CursorExpiredError as exc:
                gaps.append(
                    {
                        "agent_id": agent_id,
                        "from_sequence": cursor,
                        "resumed_at": exc.resume_after,
                        "rooms": list(exc.rooms),
                        "all_rooms": False,
                        "reason": "events older than the retention window were "
                        "dropped; re-read room context",
                    }
                )
                cursor = exc.resume_after
            reader_id = self._presence.holder_id(binding)
            # Give each of the agent's rooms that has no unread-count baseline
            # yet a baseline at the room's newest message.
            await self._buffer.ensure_counting_rooms(
                self._tenant, agent_id, reader_id, rooms
            )
            # Messages held while its cloud device woke, sent by this stream
            # from `cursor` or moved past it first: before anything is sent.
            held: dict[int, str] = {}
            try:
                held = await self._held.deliver_on_attach(
                    self._tenant, agent_id, cursor
                )
            except Exception as exc:
                if transient_failure(exc):
                    raise
                # The agent is attached all the same: what it is owed stays
                # owed, and the sweep tells the room if it never arrives.
                logger.error(
                    "[CONTROLLER] controller=%s agent=%s: could not deliver the "
                    "messages held while its device woke",
                    conn.controller_id,
                    agent_id,
                    exc_info=True,
                )
            conn.resume_cursors[agent_id] = cursor
            conn.sent_cursors[agent_id] = cursor
            attached = _Attached(
                agent_id=agent_id,
                reader_id=reader_id,
                cursor=cursor,
                counted=set(rooms),
                held=held,
            )
            self._subscribe_outcomes(attached)
            self._attached[agent_id] = attached
            self._buffer.listen(agent_id, self._bell)
            yield frame(
                "agent.attached",
                {"agent_id": agent_id, "from_seq": cursor, "rooms": sorted(rooms)},
            )
            for gap in gaps:
                yield frame("agent.gap", gap)

    async def _sent(self, attached: _Attached, raw: ControllerFrame) -> None:
        """A frame has gone out: a held message in it is now delivered. Never
        fails the stream; a mark not written leaves the message pending, and
        the next attach looks at it again."""
        if not attached.held or raw.get("event") != "agent.event":
            return
        delivery_id = attached.held.pop(raw["data"]["seq"], None)
        if delivery_id is None:
            return
        try:
            await self._held.mark_sent(self._tenant, delivery_id)
        except Exception:
            logger.warning(
                "[CONTROLLER] agent=%s: a held message was sent but not marked "
                "delivered (delivery %s)",
                attached.agent_id,
                delivery_id,
                exc_info=True,
            )

    def _subscribe_outcomes(self, attached: _Attached) -> None:
        if self._approvals is None or self._tenant_id is None:
            return

        def owe(outcome: Outcome) -> None:
            attached.outcomes[(outcome["session_id"], outcome["request_id"])] = outcome
            self._conn.wake.set()

        def recheck() -> None:
            attached.resync = True
            self._conn.wake.set()

        attached.unsubscribe = self._approvals.subscribe(
            self._tenant_id, attached.agent_id, owe, recheck
        )
        attached.resync = True

    async def _owed_outcomes(self) -> list[ControllerFrame]:
        frames: list[ControllerFrame] = []
        for attached in list(self._attached.values()):
            if attached.resync and self._approvals is not None:
                undelivered = await self._approvals.undelivered(attached.agent_id)
                attached.resync = False
                for outcome in undelivered:
                    attached.outcomes[
                        (outcome["session_id"], outcome["request_id"])
                    ] = outcome
            owed = list(attached.outcomes.values())
            attached.outcomes.clear()
            frames.extend(
                frame(
                    "agent.approval_outcome",
                    {"agent_id": attached.agent_id, "outcome": outcome},
                )
                for outcome in owed
            )
        return frames

    async def _due(self) -> list[tuple[_Attached, int]]:
        """The attached agents a delivery pass has work for, each with its
        head: events past its cursor, or rooms without an unread-count baseline
        yet. The heads are the ones this process was told with each event
        (`EventBuffer.ring`), and those it was not told are read in one query,
        so a pass woken by an event reads nothing to find it, and a pass over
        a controller's agents after each idle interval costs one read rather
        than a session per agent."""
        if not self._attached:
            return []
        heads = await self._buffer.heads(
            self._tenant, set(self._attached), fresh=self._fresh_heads
        )
        self._fresh_heads = False
        return [
            (attached, heads[attached.agent_id])
            for attached in list(self._attached.values())
            if heads[attached.agent_id] > attached.cursor
            or self._presence.rooms(attached.agent_id) - attached.counted
        ]

    async def _deliver(self, attached: _Attached, bound: int) -> list[ControllerFrame]:
        agent_id = attached.agent_id
        for room_id in self._presence.rooms(agent_id) - attached.counted:
            await self._buffer.ensure_counting(
                self._tenant, agent_id, attached.reader_id, room_id
            )
            attached.counted.add(room_id)
        # The reads below share one session (`EventBuffer.one_session`): one
        # pool checkout and one transaction for the agent's pass, not one per
        # read. The frames are built after it, and returned rather than
        # yielded, so the connection is back in the pool before any is sent.
        async with self._buffer.one_session(self._tenant):
            # `bound` is the agent's head, read before this: the read goes no
            # further than it, and a read that finds nothing moves the cursor
            # up to it. An event added to `agent_events` since is numbered above
            # it, so the cursor does not skip that event; its doorbell brings
            # the next pass.
            try:
                pending = await self._buffer.read_from(
                    self._tenant,
                    agent_id,
                    attached.cursor,
                    limit=CATCH_UP_BATCH,
                    through_seq=bound,
                )
            except CursorExpiredError as exc:
                resumed_at = exc.resume_after
                attached.cursor = resumed_at
                self._conn.sent_cursors[agent_id] = resumed_at
                return [
                    frame(
                        "agent.gap",
                        {
                            "agent_id": agent_id,
                            "from_sequence": exc.requested,
                            "resumed_at": resumed_at,
                            "rooms": list(exc.rooms),
                            "all_rooms": False,
                            "reason": str(exc),
                        },
                    )
                ]
            if not pending:
                # Events above the cursor that are no longer held — a room the
                # agent left takes its events with it — are passed, or every pass
                # would find work it can never read and spin.
                attached.cursor = max(attached.cursor, bound)
                self._conn.sent_cursors[agent_id] = attached.cursor
                return []
            # The unread counts sent with the events below, counted for the whole
            # batch at once, so that catching up on a few hundred events costs a
            # few statements per room rather than several per event.
            missed = await self._buffer.unread_batch(
                self._tenant,
                agent_id,
                [(item.room_id, item.room_seq) for item in pending if item.notifiable],
            )
        frames: list[ControllerFrame] = []
        for item in pending:
            data = item.event.model_dump(mode="json")
            data["sequence"] = item.seq
            if item.notifiable:
                unread = missed[(item.room_id, item.room_seq)]
                data["missed"] = {"count": unread.count, "reason": unread.reason}
            attached.cursor = item.seq
            self._conn.sent_cursors[agent_id] = item.seq
            frames.append(
                frame(
                    "agent.event",
                    {"agent_id": agent_id, "seq": item.seq, "event": data},
                )
            )
        return frames

    def _connection_changed(self) -> bool:
        conn = self._conn
        return (
            conn.closure is not None
            or conn.stream_token != self._token
            or bool(
                conn.detached
                or conn.rooms_changed
                or conn.session_commands
                or conn.warms
            )
            or self._presence.agents_of(conn.controller_id) != set(self._attached)
            or any(a.outcomes or a.resync for a in self._attached.values())
        )

    async def _wait(self) -> bool:
        """Wait for an event, a nudge or a change to the connection. False when
        the idle interval passed with none of them."""
        self._conn.wake.clear()
        # A bell set now was rung after the pass cleared it, for an event the
        # pass may not have read. The connection is re-checked after its wake
        # is cleared, for any change that arrived since the pass began.
        if (
            self._bell.is_set()
            or self._connection_changed()
            or self._nudges.wake.is_set()
        ):
            return True
        waiters = [
            asyncio.ensure_future(event.wait())
            for event in (self._bell, self._conn.wake, self._nudges.wake)
        ]
        try:
            done, _ = await asyncio.wait(
                waiters, timeout=self._idle, return_when=asyncio.FIRST_COMPLETED
            )
            return bool(done)
        finally:
            for waiter in waiters:
                waiter.cancel()

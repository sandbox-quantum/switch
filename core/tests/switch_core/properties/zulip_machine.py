"""A Hypothesis state machine over the Zulip bridge hearing a channel through
its event queue, on two processes sharing Postgres
(`bridge.zulip-heard-exactly-once`).

One Zulip bridge, one channel bridged to one room, run by two switch-core
processes as `main` runs them: one holds the bridge and listens through
Zulip's event queue, the other runs a quiet copy (`bridge_processes.py`).
Zulip is `FakeZulip`. Before the bridge first starts, someone wrote an hour
ago and someone two days ago. People post in a topic or in general chat, in a
topic whose messages can never be relayed (a poison message), and while the
bridge is catching up after its queue was dropped. Zulip drops the queue,
fails a call (a bad gateway, a rate limit, a dropped connection, or a refusal
it won't repeat) at the queue, at catch-up, at a topic lookup, at a channel
lookup or at a read mark, and Switch's database fails a save of the bridge's
state. The bridge is handed over as a deploy replaces the process holding
it, and the holder is killed wherever it is, with no last save, and another
process takes the bridge over. Some hand-overs come at a moment a run of
single steps seldom finds: right after a relay failed and the holder saved
its position past the message, before it reads it again; as the next holder
resumes the stored queue and a call it makes first fails; while the holder
catches up after Zulip dropped its queue; and while a message the holder
relayed is being marked read, where the holder is shut down, is killed, or
stalls past its lease and is taken over while it still runs. The queue's
position is saved at most every `POSITION_SAVE_SECONDS`, as in production it
is not saved after every event. A failure counts towards what the run
reached only once it was served.

What is checked, once everything has had time to arrive:

- Each message is in the room once, including the one written an hour before
  the first start; a poison message never, nor the one written two days
  before it.
- The bot's unread drains: everything was relayed or marked read, so a later
  catch-up won't read it again, and a poison message is given up on and
  marked read after a few tries.
- Nothing waits forever: every check is bounded by `TIMEOUT`.
- Only the process holding the bridge polls Zulip's queue, as the bridge's
  lease row in Postgres names it at each poll, whatever the adapter or its
  process believes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

import httpx
import hypothesis.strategies as st
from hypothesis.stateful import RuleBasedStateMachine, precondition, rule
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from switch_core.bridges.collaboration.lifecycle_service import (
    BRIDGE_CONNECTIONS,
    CollaborationBridgeLifecycleService,
)
from switch_core.bridges.collaboration.zulip.adapter import (
    ZulipAdapter,
    ZulipConnectionConfig,
)
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    CollaborationBridge,
    Message,
    OwnershipLease,
    Room,
    SwitchCoreProcess,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.ownership import Fence
from switch_core.process_lease import LEASE_TTL
from switch_core.tenant_context import tenant_scope
from tests.conftest import empty_the_database
from tests.switch_core.bridges.collaboration.bridge_processes import (
    TIMEOUT,
    Process,
    process_on,
)
from tests.switch_core.bridges.collaboration.zulip_fakes import (
    CONFIG,
    FakeZulip,
    error,
    form,
    html,
    rate_limited,
)

ZULIP = "zulip"
PERSON = 9
POISON_TOPIC = "poison"
UNREAD = {"operator": "is", "operand": "unread"}
# How long the room is watched for a second copy of a message, once the
# first is there.
QUIET_SECONDS = 0.2
MAX_HANDOVERS = 2
POSITION_SAVE_SECONDS = 0.3
# How long a holder waits to read a failed message again while a step hands
# the bridge over before it does: longer than any run.
REWALK_HELD_OFF_SECONDS = 3600.0

# Where a call can fail, as (method, path, which requests).
PLACES: dict[str, tuple[str, str, Callable[[httpx.Request], bool]]] = {
    "the queue": ("GET", "/api/v1/events", lambda r: True),
    "catch-up": (
        "GET",
        "/api/v1/messages",
        lambda r: "unread" in r.url.params.get("narrow", ""),
    ),
    "a topic lookup": (
        "GET",
        "/api/v1/messages",
        lambda r: '"topic"' in r.url.params.get("narrow", ""),
    ),
    "a channel lookup": ("GET", "/api/v1/streams/", lambda r: True),
    "a read mark": ("POST", "/api/v1/messages/flags", lambda r: True),
}

# Where a call can fail as a holder resumes the stored queue, before it reads
# it, as (method, path).
RESUME_PLACES: dict[str, tuple[str, str]] = {
    "the people list": ("GET", "/api/v1/users"),
    "the bot's channels": ("GET", "/api/v1/users/me/subscriptions"),
}


def _dropped() -> httpx.Response:
    raise httpx.ConnectError("the connection to Zulip dropped")


FAILURES: dict[str, Callable[[], httpx.Response]] = {
    "a bad gateway": lambda: html(502),
    "a rate limit": lambda: rate_limited(0.05),
    "a dropped connection": _dropped,
    "a refusal": lambda: error("BAD_REQUEST", "Zulip refused this, once"),
}

# How Switch's database can fail the holder's save of the bridge's state, by
# whether the state was written before the failure.
SAVE_FAILURES: dict[str, bool] = {
    "Postgres out of reach": False,
    "the answer lost once written": True,
}

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = (
    "a message in a topic",
    "a message in general chat",
    "a poison message",
    "a message while the bridge caught up",
    "Zulip dropped the queue",
    "handed the bridge over",
    "handed over before a failed relay was read again",
    "handed over while catching up",
    "handed over while marking read",
    *(f"{how} at {where}" for where in RESUME_PLACES for how in FAILURES),
    "a holder stalled past its lease, taken over while it ran",
    "killed the holder while marking read",
    "killed the holder",
    *(f"{how} at {where}" for where in PLACES for how in FAILURES),
    *(f"{how} at the state save" for how in SAVE_FAILURES),
)


@dataclass
class World:
    said: list[str] = field(default_factory=list)
    poison: list[int] = field(default_factory=list)
    # Written too long before the bridge first started to be relayed.
    too_old: list[str] = field(default_factory=list)
    topics: int = 0


@dataclass
class Gate:
    """A call to Zulip held until a step lets it go: `reached` once the call
    is held, answered once `released` is set, and `passed` once answered."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    passed: asyncio.Event = field(default_factory=asyncio.Event)

    async def hold(self) -> None:
        self.reached.set()
        await self.released.wait()


async def _within(waiting: Awaitable[None], what: Callable[[], str]) -> None:
    """Wait for `waiting`, or fail saying `what` once `TIMEOUT` has passed.
    The failure is raised outside the timeout's handler, so it carries no
    context: where the wait was cancelled differs from one replay to the
    next, and Hypothesis would report one failure as flaky."""
    try:
        await asyncio.wait_for(waiting, TIMEOUT)
        return
    except TimeoutError:
        pass
    raise AssertionError(f"waited {TIMEOUT}s for {what()}")


def _postgres_dropped() -> OperationalError:
    return OperationalError(
        "UPDATE collaboration_bridges",
        {},
        ConnectionResetError("the connection to Postgres dropped"),
    )


async def _force_stop(process: Process) -> None:
    """Stop what `process` left running when its shutdown was cut short:
    its bridges and clients as far as each stops within `TIMEOUT`, then its
    lease and cursor tasks, its signal bus and its message listener, so none
    of their connections outlives the machine."""
    for stopping in (process.bridges.stop_all, process.clients.stop_all):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(stopping(), TIMEOUT)
    for task in process.tasks:
        task.cancel()
    await asyncio.gather(*process.tasks, return_exceptions=True)
    for stopping in (process.bus.stop, process.listener.stop):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(stopping(), TIMEOUT)


def _looks_up(topic: str) -> Callable[[httpx.Request], bool]:
    """Whether a request is the lookup of `topic`'s first message."""

    def which(request: httpx.Request) -> bool:
        narrow = json.loads(request.url.params.get("narrow", "[]"))
        return {"operator": "topic", "operand": topic} in narrow

    return which


async def add_zulip_bridge(
    session_factory: async_sessionmaker[AsyncSession], stream_id: int
) -> tuple[str, str]:
    """A Zulip bridge carrying one room, bridged to channel `stream_id`.
    Returns the bridge's id and the room's."""
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        bridge_client = Client(
            transport_user_id=f"@switch-bridge-{suffix}:test",
            display_name="bridge",
            type="bridge",
        )
        session.add(bridge_client)
        await session.flush()
        row = CollaborationBridge(
            type=ZULIP,
            display_name="Zulip",
            connection_config=dict(CONFIG),
            client_id=bridge_client.id,
            status="active",
            channel_creation_enabled=False,
            preconfigured=False,
        )
        session.add(row)
        await session.flush()
        room = Room(
            transport_room_id=f"!room-{suffix}:test",
            name="bridged",
            description="",
            bridge_id=row.id,
            external_channel_id=str(stream_id),
            channel_type="channel_public",
        )
        session.add(room)
        await session.flush()
        await RoomStore().add_client(session, bridge_client.id, room.id)
        await session.commit()
        return row.id, room.id


class ZulipHeardOnce(RuleBasedStateMachine):
    url: ClassVar[str]

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self._scope = tenant_scope(TENANT_ZERO_ID)
        self._scope.__enter__()
        self.engine = create_async_engine(self.url)
        self.zulip = FakeZulip()
        self.zulip.add_user(PERSON, "Test Person")
        self.stream = self.zulip.add_stream("ops", members=(PERSON,))
        self.zulip.on("GET", "/api/v1/messages", self._poison_topics)
        self.zulip.on("POST", "/api/v1/messages/flags", self._read_marks)
        # Where a step holds the holder's next catch-up page, or its next read
        # mark of one message (by id), until it lets go. Each holds one call:
        # the ones after it, a stopping holder's included, go through.
        self.catching_up: Gate | None = None
        self.marking: tuple[int, Gate] | None = None
        self._unpatch = self.zulip.patch()
        self._tuned = self._tune()
        # Whether each poll of the queue came from the process the bridge's
        # lease names.
        self.polls: list[bool] = []
        self._call_before = ZulipAdapter._call
        machine = self

        async def recording(
            adapter: ZulipAdapter, method: str, path: str, **kwargs: Any
        ) -> dict[str, Any]:
            if any(adapter is dead for dead in machine.dead):
                raise httpx.ConnectError("the process running this adapter was killed")
            if method == "GET" and path == "/api/v1/events":
                machine.polls.append(await machine._polled_by_holder(adapter))
            return await machine._call_before(adapter, method, path, **kwargs)

        ZulipAdapter._call = recording  # type: ignore[method-assign,assignment]
        # Adapters of killed processes: whatever they still try never reaches
        # Zulip.
        self.dead: list[ZulipAdapter] = []
        # How the next save of the bridge's state fails, if it does: one by a
        # process still counted, the holder or one shutting down.
        self.save_failure: str | None = None
        self._persist_before = (
            CollaborationBridgeLifecycleService._persist_adapter_state
        )

        async def persisting(
            lifecycle: CollaborationBridgeLifecycleService,
            bridge_id: str,
            tenant_id: str,
            fence: Fence | None,
            adapter: ZulipAdapter,
            state: dict[str, object],
        ) -> None:
            how = machine.save_failure
            if how is None or not any(
                (running := p.bridges.get(machine.bridge_id)) is not None
                and running.adapter is adapter
                for p in machine.processes
            ):
                await machine._persist_before(
                    lifecycle, bridge_id, tenant_id, fence, adapter, state
                )
                return
            machine.save_failure = None
            COVERAGE[f"{how} at the state save"] += 1
            if SAVE_FAILURES[how]:
                await machine._persist_before(
                    lifecycle, bridge_id, tenant_id, fence, adapter, state
                )
            raise _postgres_dropped()

        CollaborationBridgeLifecycleService._persist_adapter_state = persisting  # type: ignore[method-assign,assignment]
        self.processes: list[Process] = []
        self._paused_seconds: float = 0.0
        self._paused_at: float | None = None
        # Processes that stalled past their lease or were killed: no longer
        # counted, and stopped only as the machine tears down.
        self.stalled: list[Process] = []
        # Holders whose shutdown timed out, part stopped: a second stop would
        # do nothing, so teardown stops what they left running by force.
        self.unstopped: list[Process] = []
        self.world = World()
        self.handovers = 0
        # A failure is planted only once the last one is settled, so stacked
        # refusals never exhaust a relay's tries. This is the machine's own
        # state: the fake's queue of failures empties on the adapter's clock.
        self.failure_planted = False
        # Whether that failure is at a read mark. A relayed message whose
        # read mark failed waits for the next mark in the adapter's memory,
        # not in its saved state, so a kill then would leave it unread
        # (though in the room once) until a catch-up reads it again: no
        # process is killed until it is settled.
        self.read_mark_failure_planted = False
        # A poison message posted since the last settle: its failures may
        # have set the holder to read unread messages again any moment.
        self.poison_unsettled = False
        try:
            self.run(self._set_up())
        except BaseException:
            self._release()
            raise

    @staticmethod
    def _tune() -> dict[str, float]:
        """Shorter waits, so a run takes seconds; put back by `_release`."""
        tuned = {
            "retry_seconds": 0.01,
            "dead_bot_retry_seconds": 0.01,
            "relay_retry_seconds": 0.05,
            "position_save_seconds": POSITION_SAVE_SECONDS,
            "catch_up_calls_per_minute": 60_000_000.0,
            "send_throttle_wait_seconds": 0.05,
        }
        before = {name: getattr(ZulipAdapter, name) for name in tuned}
        for name, value in tuned.items():
            setattr(ZulipAdapter, name, value)
        return before

    async def _poison_topics(self, request: httpx.Request) -> httpx.Response:
        narrow = json.loads(request.url.params.get("narrow", "[]"))
        if {"operator": "topic", "operand": POISON_TOPIC} in narrow:
            return error("BAD_REQUEST", "This topic breaks the bridge")
        gate = self.catching_up
        if gate is not None and UNREAD in narrow:
            self.catching_up = None
            await gate.hold()
        return await self.zulip._route(request)

    async def _read_marks(self, request: httpx.Request) -> httpx.Response:
        if self.marking is None:
            return await self.zulip._route(request)
        message_id, gate = self.marking
        if message_id not in json.loads(form(request)["messages"]):
            return await self.zulip._route(request)
        self.marking = None
        await gate.hold()
        answer = await self.zulip._route(request)
        gate.passed.set()
        return answer

    async def _polled_by_holder(self, adapter: ZulipAdapter) -> bool:
        """Whether `adapter` is the running adapter of the process the
        bridge's lease row names now: what Postgres says, not what the
        adapter's hold check or its process's ownership believes."""
        process = next(
            (
                p
                for p in [*self.processes, *self.stalled]
                if (running := p.bridges.get(self.bridge_id)) is not None
                and running.adapter is adapter
            ),
            None,
        )
        async with self.session_factory() as session:
            holder = await session.scalar(
                select(OwnershipLease.process_id).where(
                    OwnershipLease.kind == BRIDGE_CONNECTIONS,
                    OwnershipLease.key == self.bridge_id,
                )
            )
        return process is not None and holder == process.lease.process_id

    def run(self, coroutine: Any) -> Any:
        if self._paused_at is not None:
            self._paused_seconds += time.monotonic() - self._paused_at
            self._paused_at = None
        try:
            return self.loop.run_until_complete(self._with_fresh_leases(coroutine))
        finally:
            self._paused_at = time.monotonic()

    async def _with_fresh_leases(self, coroutine: Any) -> Any:
        for process in list(self.processes):
            if not process.stopped:
                await process.lease.renew()
        return await coroutine

    async def _set_up(self) -> None:
        await empty_the_database(self.engine)
        self.session_factory = create_session_factory(self.engine)
        self.bridge_id, self.room_id = await add_zulip_bridge(
            self.session_factory, self.stream
        )
        recent = "from zulip, an hour before the bridge"
        self.zulip.post(PERSON, self.stream, "before", recent, age_seconds=3600)
        self.world.said.append(recent)
        ancient = "from zulip, two days before the bridge"
        self.zulip.post(PERSON, self.stream, "before", ancient, age_seconds=2 * 86400)
        self.world.too_old.append(ancient)
        for _ in range(2):
            await self._start_process()
        await self._balance()

    async def _start_process(self) -> None:
        process = await process_on(self.url, self.session_factory)
        process.lease.monotonic = lambda: time.monotonic() - self._paused_seconds
        process.bridges.register_adapter(ZULIP, ZulipAdapter, ZulipConnectionConfig)
        self.processes.append(process)
        await process.boot()

    async def _balance(self) -> None:
        for process in self.processes:
            await process.ownership.balance()
        for process in self.processes:
            await process.settled()
        await self._until(
            lambda: any(
                self._adapter(p) is not None and self._adapter(p)._queue_id is not None  # type: ignore[union-attr]
                for p in self.processes
            ),
            "the holder to open a queue",
        )

    def _adapter(self, process: Process) -> ZulipAdapter | None:
        running = process.bridges.get(self.bridge_id)
        if running is None or not process.bridges.holds(self.bridge_id):
            return None
        adapter = running.adapter
        assert isinstance(adapter, ZulipAdapter)
        return adapter

    def teardown(self) -> None:
        self._release()

    def _release(self) -> None:
        try:
            self.loop.run_until_complete(self._stop())
        finally:
            ZulipAdapter._call = self._call_before  # type: ignore[method-assign]
            CollaborationBridgeLifecycleService._persist_adapter_state = (  # type: ignore[method-assign]
                self._persist_before
            )
            for name, value in self._tuned.items():
                setattr(ZulipAdapter, name, value)
            self._unpatch()
            self.loop.close()
            self._scope.__exit__(None, None, None)

    async def _stop(self) -> None:
        for process in [*self.processes, *self.stalled]:
            with contextlib.suppress(Exception):
                await process.stop()
        for process in self.unstopped:
            await _force_stop(process)
        await self.engine.dispose()

    async def _until(self, done: Any, what: str) -> None:
        async def wait() -> None:
            while not done():
                await asyncio.sleep(0.01)

        await _within(wait(), lambda: what)

    async def _room_bodies(self) -> Counter[str]:
        async with self.session_factory() as session:
            bodies = (
                await session.scalars(
                    select(Message.body).where(
                        Message.room_id == self.room_id,
                        Message.event_type == "m.room.message",
                    )
                )
            ).all()
        return Counter(body for body in bodies if body is not None)

    async def _stored_position(self) -> tuple[str, int] | None:
        """The queue and event the bridge's state in Postgres resumes from."""
        async with self.session_factory() as session:
            state = await session.scalar(
                select(CollaborationBridge.adapter_state).where(
                    CollaborationBridge.id == self.bridge_id
                )
            )
        if not state or "queue_id" not in state:
            return None
        return str(state["queue_id"]), int(state["last_event_id"])

    async def _stop_holders(self) -> None:
        """The process holding the bridge shuts down, as a deploy replaces
        it."""
        holders = [p for p in self.processes if p.bridges.holds(self.bridge_id)]
        for holder in holders:
            try:
                await _within(holder.stop(), lambda: "the holder to shut down")
            except AssertionError:
                self.processes.remove(holder)
                self.unstopped.append(holder)
                raise
            self.processes.remove(holder)

    async def _stall_holder(self) -> Process:
        """The process holding the bridge stalls past its lease, a long pause
        say: it stops renewing, its own clock passes half the lease, so it
        surely holds nothing any more though its work runs on until a
        balance stops it, and the database's clock passes the whole lease,
        so another process may take its work over."""
        [holder] = [p for p in self.processes if p.bridges.holds(self.bridge_id)]
        renewing = holder.lease._renewing
        assert renewing is not None
        renewing.cancel()
        await asyncio.wait({renewing})
        ahead = LEASE_TTL.total_seconds()
        holder.lease.monotonic = lambda: time.monotonic() + ahead
        async with self.session_factory() as session:
            await session.execute(
                update(SwitchCoreProcess)
                .where(SwitchCoreProcess.id == holder.lease.process_id)
                .values(beat_at=func.now() - 2 * LEASE_TTL)
            )
            await session.commit()
        self.processes.remove(holder)
        self.stalled.append(holder)
        return holder

    async def _kill_holder(self) -> None:
        """The process holding the bridge is killed, for its memory say: its
        adapter reaches Zulip no more and its listener stops wherever it
        was, with no read mark flushed and no position saved, its lease and
        cursor tasks stop, and its lease lapses, so another process may take
        its work over."""
        [holder] = [p for p in self.processes if p.bridges.holds(self.bridge_id)]
        adapter = self._adapter(holder)
        assert adapter is not None and adapter._listener is not None
        self.dead.append(adapter)
        listener = adapter._listener
        listener.cancel()
        await asyncio.wait({listener})
        for task in holder.tasks:
            task.cancel()
        await asyncio.gather(*holder.tasks, return_exceptions=True)
        await self._stall_holder()

    async def _start_another(self) -> None:
        """A new process starts beside the others, and the bridge settles on
        one of them."""
        await self._start_process()
        await self._balance()

    def _text(self) -> str:
        return f"from zulip {len(self.world.said) + len(self.world.poison) + 1}"

    # ── Steps ────────────────────────────────────────────────────────────────

    @rule(general_chat=st.booleans(), new_topic=st.booleans())
    def person_posts(self, general_chat: bool, new_topic: bool) -> None:
        """Someone writes in general chat, or in a topic (a new one or the
        first)."""
        if new_topic:
            self.world.topics += 1
        topic = "" if general_chat else f"topic {self.world.topics}"
        text = self._text()
        self.zulip.post(PERSON, self.stream, topic, text)
        self.world.said.append(text)
        COVERAGE[f"a message in {'general chat' if general_chat else 'a topic'}"] += 1

    @rule()
    def poison_post(self) -> None:
        """Someone writes a message the bridge fails on, whatever it does."""
        message = self.zulip.post(PERSON, self.stream, POISON_TOPIC, self._text())
        self.world.poison.append(message)
        self.poison_unsettled = True
        COVERAGE["a poison message"] += 1

    @rule()
    def post_while_catching_up(self) -> None:
        """Zulip drops the queue, and someone writes while the bridge is
        reading what it missed."""
        text = self._text()
        posted: list[int] = []

        def post() -> None:
            posted.append(self.zulip.post(PERSON, self.stream, "", text))

        self.zulip.after_unread_page = post
        self.zulip.expire_queues()
        self.world.said.append(text)
        self.run(self._until(lambda: bool(posted), "the bridge to catch up"))
        COVERAGE["a message while the bridge caught up"] += 1
        COVERAGE["Zulip dropped the queue"] += 1

    @rule()
    def drop_the_queue(self) -> None:
        self.zulip.expire_queues()
        COVERAGE["Zulip dropped the queue"] += 1

    def _plant(
        self,
        where: str,
        how: str,
        method: str,
        path: str,
        which: Callable[[httpx.Request], bool],
    ) -> None:
        """Zulip fails the next call to `method path` that `which` picks out,
        `how`, counted as failed at `where` once it does."""

        def respond() -> httpx.Response:
            COVERAGE[f"{how} at {where}"] += 1
            return FAILURES[how]()

        self.zulip.fail(method, path, respond, when=which)
        self.failure_planted = True
        self.read_mark_failure_planted = where == "a read mark"

    @precondition(lambda self: not self.failure_planted)
    @rule(where=st.sampled_from(sorted(PLACES)), how=st.sampled_from(sorted(FAILURES)))
    def fail_a_call(self, where: str, how: str) -> None:
        method, path, which = PLACES[where]
        self._plant(where, how, method, path, which)

    @precondition(lambda self: not self.failure_planted)
    @rule(how=st.sampled_from(sorted(FAILURES)))
    def fail_the_catch_up(self, how: str) -> None:
        """Zulip drops the queue and fails a call of the catch-up that
        follows: one planted at catch-up alone waits for a dropped queue, a
        hand-over or a rewalk to start a catch-up, and seldom sees one."""
        method, path, which = PLACES["catch-up"]
        self._plant("catch-up", how, method, path, which)
        self.zulip.expire_queues()
        COVERAGE["Zulip dropped the queue"] += 1

    @precondition(lambda self: not self.failure_planted)
    @rule(how=st.sampled_from(sorted(SAVE_FAILURES)))
    def fail_a_save(self, how: str) -> None:
        """Switch's database fails the holder's next save of the bridge's
        state, before it is written or once it is, counted once it does."""
        self.save_failure = how
        self.failure_planted = True

    @precondition(lambda self: self.handovers < MAX_HANDOVERS)
    @rule()
    def hand_over(self) -> None:
        """The process holding the bridge shuts down, as a deploy replaces
        it, and a new process starts beside the other."""

        async def go() -> None:
            await self._stop_holders()
            await self._start_another()

        self.run(go())
        self.handovers += 1
        COVERAGE["handed the bridge over"] += 1

    @precondition(
        lambda self: (
            self.handovers < MAX_HANDOVERS
            and not self.failure_planted
            and not self.poison_unsettled
        )
    )
    @rule()
    def hand_over_before_a_rewalk(self) -> None:
        """Someone writes in a new topic, and the holder fails to relay it for
        a reason Zulip won't repeat. It saves its position past the message,
        leaving it unread to read again later, and is shut down before it
        does: the next holder relays it. Counted only where the message was
        still unread as the holder shut down."""
        self.world.topics += 1
        topic = f"topic {self.world.topics}"
        text = self._text()
        unread_at_shutdown = False

        async def saved_past(events: dict[str, int]) -> bool:
            stored = await self._stored_position()
            if stored is None:
                return False
            queue_id, last_event_id = stored
            queue = self.zulip.queues.get(queue_id)
            if queue is None or not queue.alive:
                return False
            # A queue registered after the message never had it.
            return queue_id not in events or last_event_id >= events[queue_id]

        async def until_saved_past(events: dict[str, int]) -> None:
            while not await saved_past(events):
                await asyncio.sleep(0.01)

        async def go() -> None:
            nonlocal unread_at_shutdown
            relay_retry_seconds = ZulipAdapter.relay_retry_seconds
            ZulipAdapter.relay_retry_seconds = REWALK_HELD_OFF_SECONDS
            try:
                self.zulip.fail(
                    "GET",
                    "/api/v1/messages",
                    FAILURES["a refusal"],
                    when=_looks_up(topic),
                )
                refusal = self.zulip.failures[-1]
                message = self.zulip.post(PERSON, self.stream, topic, text)
                self.world.said.append(text)
                events = {
                    queue_id: queue.next_id - 1
                    for queue_id, queue in self.zulip.queues.items()
                    if queue.alive
                }
                await self._until(
                    lambda: refusal not in self.zulip.failures,
                    "the holder to fail to relay the message",
                )
                await _within(
                    until_saved_past(events),
                    lambda: (
                        "the holder to save its position past a message "
                        "whose relay failed"
                    ),
                )
            finally:
                ZulipAdapter.relay_retry_seconds = relay_retry_seconds
            unread_at_shutdown = message in self.zulip.unread
            await self._stop_holders()
            await self._start_another()

        self.run(go())
        self.handovers += 1
        self.failure_planted = True
        if unread_at_shutdown:
            COVERAGE["handed over before a failed relay was read again"] += 1

    @precondition(
        lambda self: self.handovers < MAX_HANDOVERS and not self.failure_planted
    )
    @rule(
        where=st.sampled_from(sorted(RESUME_PLACES)),
        how=st.sampled_from(sorted(FAILURES)),
    )
    def hand_over_while_resuming_fails(self, where: str, how: str) -> None:
        """The holder shuts down, and the next holder's call to Zulip as it
        resumes the stored queue fails, before it has read the queue: it
        resumes again."""
        method, path = RESUME_PLACES[where]
        self._plant(where, how, method, path, lambda r: r.url.path == path)

        async def go() -> None:
            await self._stop_holders()
            await self._start_another()

        self.run(go())
        self.handovers += 1

    @precondition(lambda self: self.handovers < MAX_HANDOVERS)
    @rule()
    def hand_over_while_catching_up(self) -> None:
        """Zulip drops the queue, someone writes, and the holder is shut down
        while it reads what it missed: the next holder catches up on it."""
        text = self._text()

        async def go() -> None:
            gate = Gate()
            self.catching_up = gate
            try:
                self.zulip.expire_queues()
                self.zulip.post(PERSON, self.stream, "", text)
                self.world.said.append(text)
                await self._until(gate.reached.is_set, "the holder to catch up")
                await self._stop_holders()
            finally:
                self.catching_up = None
                gate.released.set()
            await self._start_another()

        self.run(go())
        self.handovers += 1
        COVERAGE["handed over while catching up"] += 1
        COVERAGE["Zulip dropped the queue"] += 1

    @precondition(
        lambda self: (
            self.handovers < MAX_HANDOVERS and not self.read_mark_failure_planted
        )
    )
    @rule(stalled=st.booleans())
    def hand_over_while_marking_read(self, stalled: bool) -> None:
        """Someone writes, and the holder has relayed it into the room but
        not yet marked it read when it is shut down, or when it stalls past
        its lease and is taken over while it still runs, in which case its
        read mark goes through beside the new holder."""
        self.run(self._while_marking_read("stalled" if stalled else "shut down"))
        self.handovers += 1
        COVERAGE["handed over while marking read"] += 1
        if stalled:
            COVERAGE["a holder stalled past its lease, taken over while it ran"] += 1

    @precondition(
        lambda self: (
            self.handovers < MAX_HANDOVERS and not self.read_mark_failure_planted
        )
    )
    @rule()
    def kill_while_marking_read(self) -> None:
        """Someone writes, and the holder is killed once it has relayed it
        into the room but before it has marked it read: the next holder
        hears it again from the position saved before it, and marks it read
        without relaying it twice."""
        self.run(self._while_marking_read("killed"))
        self.handovers += 1
        COVERAGE["killed the holder while marking read"] += 1

    async def _while_marking_read(self, how: str) -> None:
        """Someone writes, and once the holder has relayed it and is marking
        it read, it is shut down, stalls or is killed (`how`), and another
        process takes the bridge over."""
        text = self._text()
        gate = Gate()
        message = self.zulip.post(PERSON, self.stream, "", text)
        self.marking = (message, gate)
        self.world.said.append(text)
        stalled_holder: Process | None = None
        try:
            await self._until(
                gate.reached.is_set, "the holder to mark the message read"
            )
            if how == "stalled":
                stalled_holder = await self._stall_holder()
                await self._start_another()
            elif how == "killed":
                await self._kill_holder()
            else:
                await self._stop_holders()
        finally:
            self.marking = None
            gate.released.set()
        if stalled_holder is None:
            await self._start_another()
            return
        await self._until(
            gate.passed.is_set, "the stalled holder's read mark to go through"
        )
        # It runs on beside the new holder until its next balance stops its
        # work, as its timer would.
        await asyncio.sleep(QUIET_SECONDS)
        await stalled_holder.ownership.balance()

    @precondition(
        lambda self: (
            self.handovers < MAX_HANDOVERS and not self.read_mark_failure_planted
        )
    )
    @rule()
    def kill_the_holder(self) -> None:
        """The process holding the bridge is killed wherever it is, and a new
        process starts beside the other: the bridge resumes from the position
        last saved."""

        async def go() -> None:
            await self._kill_holder()
            await self._start_another()

        self.run(go())
        self.handovers += 1
        COVERAGE["killed the holder"] += 1

    @rule()
    def settle(self) -> None:
        self.run(self._check())
        self.zulip.failures.clear()
        self.save_failure = None
        self.failure_planted = False
        self.read_mark_failure_planted = False
        self.poison_unsettled = False

    async def _check(self) -> None:
        bodies: Counter[str] = Counter()

        async def read() -> None:
            nonlocal bodies
            while True:
                bodies = await self._room_bodies()
                if all(bodies.get(text, 0) >= 1 for text in self.world.said):
                    return
                await asyncio.sleep(0.02)

        await _within(
            read(),
            lambda: (
                "every message to be in the room; missing "
                f"{[t for t in self.world.said if bodies.get(t, 0) == 0]}, unread on "
                f"Zulip {sorted(self.zulip.unread)}"
            ),
        )

        async def drained() -> None:
            while self.zulip.unread:
                await asyncio.sleep(0.02)

        await _within(
            drained(),
            lambda: (
                f"the bot's unread to drain; still unread "
                f"{sorted(self.zulip.unread)}, poison messages {self.world.poison}"
            ),
        )
        await asyncio.sleep(QUIET_SECONDS)
        bodies = await self._room_bodies()
        for text in self.world.said:
            assert bodies[text] == 1, f"{text!r} is in the room {bodies[text]} times"
        poison_texts = {
            str(self.zulip.messages[m]["content"]) for m in self.world.poison
        }
        assert not poison_texts & set(bodies), "a poison message reached the room"
        assert not set(self.world.too_old) & set(bodies), (
            "a message from days before the bridge first started reached the room"
        )
        assert not self.zulip.unread, (
            f"unread on Zulip is {sorted(self.zulip.unread)}, poison messages "
            f"{self.world.poison} included"
        )
        assert all(self.polls), (
            "a process polled Zulip's queue while the bridge's lease named another"
        )


def machine_on(url: str) -> type[ZulipHeardOnce]:
    return type("ZulipHeardOnceOnPostgres", (ZulipHeardOnce,), {"url": url})

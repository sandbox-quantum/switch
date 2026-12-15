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
lookup or at a read mark, and the bridge is handed over as a deploy replaces
the process holding it. The queue's position is saved at most every
`POSITION_SAVE_SECONDS`, as in production it is not saved after every event.

What is checked, once everything has had time to arrive:

- Each message is in the room once, including the one written an hour before
  the first start; a poison message never, nor the one written two days
  before it.
- The bot's unread drains to poison messages: everything else was relayed or
  marked read, so a later catch-up won't read it again, and a poison message
  is given up on and marked read after a few tries.
- Nothing waits forever: every check is bounded by `TIMEOUT`.
- Only the process holding the bridge polls Zulip's queue.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

import httpx
import hypothesis.strategies as st
from hypothesis.stateful import RuleBasedStateMachine, precondition, rule
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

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
    Room,
)
from switch_core.db.stores.room_store import RoomStore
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
    html,
    rate_limited,
)

ZULIP = "zulip"
PERSON = 9
POISON_TOPIC = "poison"
# How long the room is watched for a second copy of a message, once the
# first is there.
QUIET_SECONDS = 0.2
MAX_HANDOVERS = 2
POSITION_SAVE_SECONDS = 0.3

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


def _dropped() -> httpx.Response:
    raise httpx.ConnectError("the connection to Zulip dropped")


FAILURES: dict[str, Callable[[], httpx.Response]] = {
    "a bad gateway": lambda: html(502),
    "a rate limit": lambda: rate_limited(0.05),
    "a dropped connection": _dropped,
    "a refusal": lambda: error("BAD_REQUEST", "Zulip refused this, once"),
}

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = (
    "a message in a topic",
    "a message in general chat",
    "a poison message",
    "a message while the bridge caught up",
    "Zulip dropped the queue",
    "handed the bridge over",
    *(f"{how} at {where}" for where in PLACES for how in FAILURES),
)


@dataclass
class World:
    said: list[str] = field(default_factory=list)
    poison: list[int] = field(default_factory=list)
    # Written too long before the bridge first started to be relayed.
    too_old: list[str] = field(default_factory=list)
    topics: int = 0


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
        self._unpatch = self.zulip.patch()
        self._tuned = self._tune()
        # Whether each poll of the queue came from a process holding the bridge.
        self.polls: list[bool] = []
        self._call_before = ZulipAdapter._call
        machine = self

        async def recording(
            adapter: ZulipAdapter, method: str, path: str, **kwargs: Any
        ) -> dict[str, Any]:
            if method == "GET" and path == "/api/v1/events":
                machine.polls.append(adapter.still_holds())
            return await machine._call_before(adapter, method, path, **kwargs)

        ZulipAdapter._call = recording  # type: ignore[method-assign,assignment]
        self.processes: list[Process] = []
        self.world = World()
        self.handovers = 0
        # A failure is planted only once the last one is settled, so stacked
        # refusals never exhaust a relay's tries. This is the machine's own
        # state: the fake's queue of failures empties on the adapter's clock.
        self.failure_planted = False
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
        return await self.zulip._route(request)

    def run(self, coroutine: Any) -> Any:
        return self.loop.run_until_complete(coroutine)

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
            self.run(self._stop())
        finally:
            ZulipAdapter._call = self._call_before  # type: ignore[method-assign]
            for name, value in self._tuned.items():
                setattr(ZulipAdapter, name, value)
            self._unpatch()
            self.loop.close()
            self._scope.__exit__(None, None, None)

    async def _stop(self) -> None:
        for process in self.processes:
            with contextlib.suppress(Exception):
                await process.stop()
        await self.engine.dispose()

    async def _until(self, done: Any, what: str) -> None:
        async def wait() -> None:
            while not done():
                await asyncio.sleep(0.01)

        try:
            await asyncio.wait_for(wait(), TIMEOUT)
        except TimeoutError:
            raise AssertionError(f"waited {TIMEOUT}s for {what}") from None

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

    @precondition(lambda self: not self.failure_planted)
    @rule(where=st.sampled_from(sorted(PLACES)), how=st.sampled_from(sorted(FAILURES)))
    def fail_a_call(self, where: str, how: str) -> None:
        method, path, which = PLACES[where]
        self.zulip.fail(method, path, FAILURES[how], when=which)
        self.failure_planted = True
        COVERAGE[f"{how} at {where}"] += 1

    @precondition(lambda self: self.handovers < MAX_HANDOVERS)
    @rule()
    def hand_over(self) -> None:
        """The process holding the bridge shuts down, as a deploy replaces
        it, and a new process starts beside the other."""

        async def go() -> None:
            holders = [p for p in self.processes if p.bridges.holds(self.bridge_id)]
            for holder in holders:
                await holder.stop()
                self.processes.remove(holder)
            await self._start_process()
            await self._balance()

        self.run(go())
        self.handovers += 1
        COVERAGE["handed the bridge over"] += 1

    @rule()
    def settle(self) -> None:
        self.run(self._check())
        self.zulip.failures.clear()
        self.failure_planted = False

    async def _check(self) -> None:
        bodies: Counter[str] = Counter()

        async def read() -> None:
            nonlocal bodies
            while True:
                bodies = await self._room_bodies()
                if all(bodies.get(text, 0) >= 1 for text in self.world.said):
                    return
                await asyncio.sleep(0.02)

        try:
            await asyncio.wait_for(read(), TIMEOUT)
        except TimeoutError:
            missing = [t for t in self.world.said if bodies.get(t, 0) == 0]
            raise AssertionError(
                f"waited {TIMEOUT}s for every message to be in the room; "
                f"missing {missing}, unread on Zulip {sorted(self.zulip.unread)}"
            ) from None
        await self._until(
            lambda: self.zulip.unread <= set(self.world.poison),
            f"the bot's unread to drain to the poison messages "
            f"{self.world.poison}, not {sorted(self.zulip.unread)}",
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
        assert self.zulip.unread <= set(self.world.poison), (
            f"unread on Zulip is {sorted(self.zulip.unread)}, "
            f"more than the poison messages {self.world.poison}"
        )
        assert all(self.polls), (
            "a process polled Zulip's queue without holding the bridge"
        )


def machine_on(url: str) -> type[ZulipHeardOnce]:
    return type("ZulipHeardOnceOnPostgres", (ZulipHeardOnce,), {"url": url})

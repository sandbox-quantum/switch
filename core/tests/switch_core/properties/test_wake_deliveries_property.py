"""`delivery.held-for-wake-answered-or-told`, over generated runs on Postgres.

Messages are held for an agent while its box wakes (`wake_deliveries`), and
its controller connects any number of times, to any Core process, from where
its relay had got to or from Core's head (what happened on dev, when the
controller didn't name the agent). Core restarts in between, the agent
answers some of what it was sent, and the sweep runs on time or late.

The controller's relay is modelled as the real one keeps it (`agent-hub.ts`):
attached at the stream's cursor unless it has seen further, and dropping any
event numbered at or below what it has seen. After every step:

- no message reaches the relay twice, and none after the room was told it
  wasn't taken;
- what reaches the relay arrives oldest first;
- each held message is at most one own event;

and once the box is back every held message not already told about has
reached the relay, and once the sweep has run past the timeout every one was
taken or the room was told once.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentEventRow,
    AgentSessionActivityItem,
    WakeDelivery,
)
from switch_core.db.session_scope import tenant_session
from switch_core.delivery.wake_deliveries import (
    WAKE_DELIVERY_TIMEOUT,
    WakeDeliveries,
    WakeDeliverySweeper,
    record_held,
)
from switch_core.tenant_context import tenant_scope
from tests.conftest import empty_the_database
from tests.db_buffer import say
from tests.switch_core.management.harness import (
    add_member,
    add_room,
    build_harness,
    enroll_console,
    place_agent,
)
from tests.switch_core.management.test_wake_deliveries import _message
from tests.switch_core.properties.shards import Shard

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = ("sent_as_is", "moved", "taken", "told", "restart")


@dataclass(frozen=True)
class Hold:
    pass


@dataclass(frozen=True)
class Connect:
    # "relay": from where the relay had got to; "head": from Core's head;
    # "replay": from before everything, as Core's wake replay can start.
    cursor: Literal["relay", "head", "replay"]


@dataclass(frozen=True)
class Restart:
    pass


@dataclass(frozen=True)
class Answer:
    # Which of the messages the relay has, oldest first, the agent answers.
    which: int


@dataclass(frozen=True)
class Sweep:
    late: bool


Step = Hold | Connect | Restart | Answer | Sweep

STEPS = st.lists(
    st.one_of(
        st.just(Hold()),
        st.builds(Connect, st.sampled_from(["relay", "head", "replay"])),
        st.just(Restart()),
        st.builds(Answer, st.integers(0, 4)),
        st.builds(Sweep, st.booleans()),
    ),
    min_size=1,
    max_size=12,
)


@dataclass
class Relay:
    """The controller's relay, as `agent-hub.ts` keeps an agent."""

    head: int | None = None
    received: list[str] = field(default_factory=list)

    def attach(self, cursor: int) -> None:
        if self.head is None or cursor > self.head:
            self.head = cursor

    def ingest(self, seq: int, key: str) -> None:
        assert self.head is not None
        if seq <= self.head:
            return
        self.head = seq
        self.received.append(key)


class _Posts:
    def __init__(self) -> None:
        self.keys: list[str] = []
        # The held message each line was for: its thread, which is the message.
        self.about: list[str] = []

    async def __call__(
        self,
        tenant_id: str,
        agent_id: str,
        room_id: str,
        body: str,
        *,
        thread_root_id: str | None,
        client_txn_id: str,
    ) -> str | None:
        self.keys.append(client_txn_id)
        assert thread_root_id is not None
        self.about.append(thread_root_id)
        return "$told"


async def _no_rebind(_tenant_id: str, _controller_id: str) -> None:
    """The unbound check isn't what this property exercises."""


async def _run(url: str, steps: list[Step]) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        await empty_the_database(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        with tenant_scope(TENANT_ZERO_ID):
            await _scenario(factory, steps)
    finally:
        await engine.dispose()


async def _scenario(factory: async_sessionmaker[Any], steps: list[Step]) -> None:
    harness = build_harness(factory)
    owner = await add_member(factory, f"ada-{uuid.uuid4().hex[:6]}")
    async with harness.client() as client:
        controller = await enroll_console(harness, client, owner)
        agent_id = await place_agent(client, controller, name="reviewer")
    room_id = await add_room(factory, agent_id)
    buffer = harness.protocol.event_buffer
    relay = Relay()
    held: list[str] = []
    told: dict[str, int] = {}
    taken: set[str] = set()
    posts = _Posts()

    def sweeper() -> WakeDeliverySweeper:
        return WakeDeliverySweeper(
            session_factory=factory,
            presence=harness.protocol.connections.controllers,
            post_as_agent=posts,
            keyed_id_key=lambda: None,
            rebind=_no_rebind,
            interval_seconds=1.0,
        )

    async def connect(cursor_from: Literal["relay", "head", "replay"]) -> None:
        head = await buffer.head(TENANT_ZERO_ID, agent_id)
        if cursor_from == "replay":
            cursor = await buffer.before_retained(TENANT_ZERO_ID, agent_id)
        elif cursor_from == "relay" and relay.head is not None:
            cursor = relay.head
        else:
            cursor = head
        held = WakeDeliveries(factory, buffer)
        owed = await held.deliver_on_attach(TENANT_ZERO_ID, agent_id, cursor)
        async with tenant_session(factory, TENANT_ZERO_ID) as session:
            for held_row in (await session.scalars(select(WakeDelivery))).all():
                if held_row.id in owed.values():
                    COVERAGE["moved" if held_row.delivered_seq else "sent_as_is"] += 1
        relay.attach(cursor)
        for event in await buffer.read_from(TENANT_ZERO_ID, agent_id, cursor):
            # Sent: as the stream does once a frame has gone out.
            if event.seq in owed:
                await held.mark_sent(TENANT_ZERO_ID, owed[event.seq])
            before = len(relay.received)
            relay.ingest(event.seq, event.event.payload.message_id)  # type: ignore[union-attr]
            if len(relay.received) > before:
                key = relay.received[-1]
                assert key not in relay.received[:-1], f"{key} reached the relay twice"
                assert key not in told, (
                    f"{key} reached the relay after the room was told"
                )

    async def sweep(late: bool) -> None:
        now = datetime.now(UTC) + (
            WAKE_DELIVERY_TIMEOUT + timedelta(seconds=1) if late else timedelta(0)
        )
        await sweeper().sweep_once(now)
        for key in posts.about:
            if key not in told:
                told[key] = 1
                COVERAGE["told"] += 1

    for step in steps:
        match step:
            case Hold():
                row = await say(factory, room_id, f"m{len(held)}", sender="@ada:test")
                await buffer.enqueue(
                    TENANT_ZERO_ID,
                    agent_id,
                    room_id,
                    _message(
                        room_id, f"m{len(held)}", message_id=row.transport_event_id
                    ),
                    room_seq=row.seq,
                    message_key=row.transport_event_id,
                )
                await record_held(
                    factory,
                    tenant_id=TENANT_ZERO_ID,
                    agent_id=agent_id,
                    room_id=room_id,
                    message_key=row.transport_event_id,
                    room_seq=row.seq,
                    reply_thread_root=row.transport_event_id,
                    sender="@ada:test",
                    controller_id=controller.controller_id,
                    machine_id=None,
                    cause="waking",
                    now=datetime.now(UTC),
                )
                held.append(row.transport_event_id)
            case Connect(cursor=cursor_from):
                await connect(cursor_from)
            case Restart():
                # Nothing of Core's survives but the database.
                harness = build_harness(factory)
                buffer = harness.protocol.event_buffer
                COVERAGE["restart"] += 1
            case Answer(which=which):
                waiting = [key for key in relay.received if key not in taken]
                if waiting:
                    key = waiting[min(which, len(waiting) - 1)]
                    await _start_turn(factory, agent_id, room_id, key)
                    taken.add(key)
                    COVERAGE["taken"] += 1
            case Sweep(late=late):
                await sweep(late)
        await _check(factory, agent_id, held, relay)

    # The box is back: everything not already told about arrives at once.
    await connect("relay")
    for key in held:
        assert key in relay.received or key in told, (
            f"{key} didn't arrive when the box came back: received="
            f"{relay.received} told={sorted(told)}"
        )
    # And the sweep runs past the timeout.
    await sweep(late=True)
    for key in held:
        assert (key in relay.received and key in taken) or key in told, (
            f"{key} was neither taken nor told about: received={relay.received} "
            f"taken={sorted(taken)} told={sorted(told)}"
        )
    assert len(posts.keys) == len(set(posts.keys)), "a room was told twice"


async def _check(
    factory: async_sessionmaker[Any], agent_id: str, held: list[str], relay: Relay
) -> None:
    order = [held.index(key) for key in relay.received]
    assert order == sorted(order), f"out of order: {relay.received}"
    async with tenant_session(factory, TENANT_ZERO_ID) as session:
        keys = (
            await session.scalars(
                select(AgentEventRow.message_key).where(
                    AgentEventRow.agent_id == agent_id
                )
            )
        ).all()
    counts = Counter(keys)
    assert all(counts[key] <= 1 for key in held), f"copied: {counts}"


async def _start_turn(
    factory: async_sessionmaker[Any], agent_id: str, room_id: str, key: str
) -> None:
    async with tenant_session(factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=agent_id,
                session_id="s",
                turn_id=key,
                item_id="turn",
                kind="turn",
                revision=1,
                status="running",
                title="Working",
                text="",
                room_id=room_id,
                message_id=key,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()


@pytest.mark.property("delivery.held-for-wake-answered-or-told")
def test_held_messages_are_answered_or_told(postgres_schema: str, shard: Shard) -> None:
    @settings(shard.of(settings()))
    @given(steps=STEPS)
    def run(steps: list[Step]) -> None:
        asyncio.run(_run(postgres_schema, steps))

    run()
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("delivery.held-for-wake-answered-or-told")
def test_the_dev_incident_replayed(postgres_schema: str) -> None:
    """Held while the box woke; the controller connected and was attached at
    Core's head; Core restarted; the controller connected again from where
    its relay had got to. The message still arrives, once."""
    asyncio.run(
        _run(
            postgres_schema,
            [Hold(), Connect("head"), Restart(), Connect("relay"), Answer(0)],
        )
    )

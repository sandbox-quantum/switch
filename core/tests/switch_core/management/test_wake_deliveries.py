"""Messages held while an agent's cloud device woke (`delivery/wake_deliveries.py`).

The promise: after a wake, every message held for the agent reaches it once,
oldest first, whichever Core process its controller connects to and across a
restart; or the room is told plainly that it didn't, and the team is alerted.

Against Postgres, through the real connection route, Core's controller stream
and event buffer, as `test_wake_replay.py` reads them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.types import AgentEvent, MessagePayload
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentEventRow,
    AgentSessionActivityItem,
    Client,
    ClientRoom,
    CloudMachine,
    MachineWorkspace,
    Room,
    TenantMember,
    User,
    WakeDelivery,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_controller_store import AgentControllerStore
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.delivery import wake_deliveries
from switch_core.delivery.wake_deliveries import (
    NOTICE_AGENT_DIDNT_CONNECT,
    NOTICE_DEVICE_DIDNT_START,
    NOTICE_GENERIC,
    NOTICE_NOT_STARTED_YET,
    WAKE_DELIVERY_TIMEOUT,
    WakeDeliveries,
    WakeDeliverySweeper,
    notice_key,
    record_held,
)
from switch_core.management.bindings import load_bindings, reconcile_controller_bindings
from switch_core.room_read_only import RoomReadOnly
from switch_core.visibility.alerts import Condition, Verdict, apply_alert, open_alerts
from switch_core.visibility.box_identity import box_keyed_id
from switch_core.visibility.keyed_id import KeyedIdKey
from tests.conftest import RLSHarness
from tests.db_buffer import say
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    add_room,
    build_harness,
    connect,
    cookies_for,
    enroll_console,
    open_connection,
    open_stream,
    place_agent,
    take,
)
from tests.switch_core.management.test_wake_replay import (
    _on_cloud_machine,
    _set_last_seen,
)

KEY = KeyedIdKey(b"k" * 32, "k1")
SENDER = "@ada:test"


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


def _message(room_id: str, body: str, *, message_id: str) -> AgentEvent:
    return AgentEvent(
        type="message",
        room_id=room_id,
        payload=MessagePayload(
            addressed=True,
            sender=SENDER,
            sender_name="Ada",
            message_id=message_id,
            body=body,
            timestamp=0,
        ),
    )


@dataclass
class Held:
    seq: int
    key: str
    room_seq: int


async def _hold(
    harness: Harness,
    controller: EnrolledController,
    agent_id: str,
    room_id: str,
    body: str,
    *,
    at: datetime | None = None,
    machine_id: str | None = None,
) -> Held:
    """A message addressed to the agent while its box wakes, as the recipient
    leaves it: the room row, the agent's own event, and the row saying it is
    owed (`record_held`)."""
    row = await say(
        harness.session_factory, room_id, body, sender=SENDER, sender_name="Ada"
    )
    seq = await harness.protocol.event_buffer.enqueue(
        TENANT_ZERO_ID,
        agent_id,
        room_id,
        _message(room_id, body, message_id=row.transport_event_id),
        room_seq=row.seq,
        message_key=row.transport_event_id,
    )
    await record_held(
        harness.session_factory,
        tenant_id=TENANT_ZERO_ID,
        agent_id=agent_id,
        room_id=room_id,
        message_key=row.transport_event_id,
        room_seq=row.seq,
        reply_thread_root=row.transport_event_id,
        sender=SENDER,
        controller_id=controller.controller_id,
        machine_id=machine_id,
        cause="waking",
        now=at or datetime.now(UTC),
    )
    return Held(seq=seq, key=row.transport_event_id, room_seq=row.seq)


async def _setup(harness: Harness) -> tuple[EnrolledController, str, str]:
    owner = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        controller = await enroll_console(harness, client, owner)
        agent_id = await place_agent(client, controller, name="reviewer")
    room_id = await add_room(harness.session_factory, agent_id)
    return controller, agent_id, room_id


async def _head(harness: Harness, agent_id: str) -> int:
    return await harness.protocol.event_buffer.head(TENANT_ZERO_ID, agent_id)


async def _rows(harness: Harness, agent_id: str) -> list[WakeDelivery]:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        return list(
            (
                await session.scalars(
                    select(WakeDelivery)
                    .where(WakeDelivery.agent_id == agent_id)
                    .order_by(WakeDelivery.created_at)
                )
            ).all()
        )


async def _own_events(harness: Harness, agent_id: str, key: str) -> list[int]:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        return list(
            (
                await session.scalars(
                    select(AgentEventRow.seq).where(
                        AgentEventRow.agent_id == agent_id,
                        AgentEventRow.message_key == key,
                    )
                )
            ).all()
        )


async def _connect_and_take(
    harness: Harness,
    controller: EnrolledController,
    cursors: dict[str, int | str],
    frames: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Open the controller's connection with `cursors`, take `frames` frames,
    and check nothing else follows. Returns the attach and the events sent."""
    async with harness.client() as client:
        opened = await open_connection(client, controller, cursors)
    stream = await open_stream(harness, controller, opened)
    try:
        taken = await take(stream, frames)
        with pytest.raises(asyncio.TimeoutError):
            await take(stream, 1, timeout=0.5)
    finally:
        await stream.aclose()  # type: ignore[attr-defined]
    [attached] = [data for name, data in taken if name == "agent.attached"]
    events = [data for name, data in taken if name == "agent.event"]
    return attached, events


def _bodies(events: list[dict[str, Any]]) -> list[str]:
    return [e["event"]["payload"]["body"] for e in events]


# ── Bound and delivered within seconds of the controller connecting ───────────


async def test_an_agent_the_controller_didnt_name_still_gets_the_message_that_woke_it(
    harness: Harness,
) -> None:
    """The dev incident: the box's controller connected naming no agent (its
    saved assignment unreadable after an update), so Core attached the agent
    at its head, past the message that woke the box, and never sent it."""
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    say_row = await say(harness.session_factory, room_id, "are you there?")
    woke = await harness.protocol.event_buffer.enqueue(
        TENANT_ZERO_ID,
        agent_id,
        room_id,
        _message(room_id, "are you there?", message_id=say_row.transport_event_id),
        room_seq=say_row.seq,
        message_key=say_row.transport_event_id,
    )

    attached, events = await _connect_and_take(harness, controller, {}, 3)

    assert attached["from_seq"] == woke - 1
    assert _bodies(events) == ["are you there?"]


async def test_a_held_message_is_sent_as_it_is_when_the_stream_starts_before_it(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    before = await _head(harness, agent_id)
    held = await _hold(harness, controller, agent_id, room_id, "hello")

    attached, events = await _connect_and_take(
        harness, controller, {agent_id: before}, 3
    )

    assert attached["from_seq"] == before
    assert [e["seq"] for e in events] == [held.seq]
    [row] = await _rows(harness, agent_id)
    assert (row.state, row.delivered_seq) == ("delivered", None)


# ── Across a restart, and on two processes ────────────────────────────────────


async def test_a_message_held_before_a_restart_is_delivered_after_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Held by one Core process, which then restarts: the controller connects
    to the new process, which has nothing in memory, and already holds a
    cursor past the message (attached at its head before). It gets it."""
    before = build_harness(session_factory)
    controller, agent_id, room_id = await _setup(before)
    held = await _hold(before, controller, agent_id, room_id, "still there?")
    past_it = await _head(before, agent_id)

    after = build_harness(session_factory)
    await load_bindings(
        session_factory=session_factory,
        definitions=AgentDefinitionStore(),
        presence=after.protocol.connections.controllers,
    )
    controller.harness = after
    attached, events = await _connect_and_take(
        after, controller, {agent_id: past_it}, 3
    )

    assert attached["from_seq"] == past_it
    assert _bodies(events) == ["still there?"]
    [event] = events
    assert event["seq"] > past_it
    [row] = await _rows(after, agent_id)
    assert (row.state, row.delivered_seq) == ("delivered", event["seq"])
    # The same row, moved: the message is in the agent's own events once.
    assert await _own_events(after, agent_id, held.key) == [event["seq"]]


async def test_two_processes_attaching_the_agent_at_once_deliver_it_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    here = build_harness(session_factory)
    there = build_harness(session_factory)
    controller, agent_id, room_id = await _setup(here)
    held = await _hold(here, controller, agent_id, room_id, "once please")
    head = await _head(here, agent_id)

    here_held = WakeDeliveries(session_factory, here.protocol.event_buffer)
    owed = await asyncio.gather(
        here_held.deliver_on_attach(TENANT_ZERO_ID, agent_id, head),
        WakeDeliveries(session_factory, there.protocol.event_buffer).deliver_on_attach(
            TENANT_ZERO_ID, agent_id, head
        ),
    )
    for delivery_id in [d for each in owed for d in each.values()]:
        await here_held.mark_sent(TENANT_ZERO_ID, delivery_id)
    # And once more, as a third attach would.
    await here_held.deliver_on_attach(TENANT_ZERO_ID, agent_id, head + 1)

    [row] = await _rows(here, agent_id)
    assert row.state == "delivered"
    assert await _own_events(here, agent_id, held.key) == [row.delivered_seq]
    assert await _head(here, agent_id) == head + 1


# ── Several messages, in order ────────────────────────────────────────────────


async def test_several_messages_sent_while_it_woke_all_arrive_in_order(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    for body in ("one", "two", "three"):
        await _hold(harness, controller, agent_id, room_id, body)
    past_them = await _head(harness, agent_id)

    _attached, events = await _connect_and_take(
        harness, controller, {agent_id: past_them}, 5
    )

    assert _bodies(events) == ["one", "two", "three"]
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    assert all(e["seq"] > past_them for e in events)


async def test_one_skipped_message_moves_the_newer_ones_too_so_order_holds(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "older")
    between = await _head(harness, agent_id)
    await _hold(harness, controller, agent_id, room_id, "newer")

    _attached, events = await _connect_and_take(
        harness, controller, {agent_id: between}, 4
    )

    assert _bodies(events) == ["older", "newer"]


# ── Nothing delivered, or said, where it shouldn't be ─────────────────────────


async def test_nothing_is_delivered_for_a_person_who_left_the_chat(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    person = await _member_client(harness, room_id, SENDER)
    await _hold(harness, controller, agent_id, room_id, "secret")
    await _leave(harness, person, room_id)
    head = await _head(harness, agent_id)

    _attached, events = await _connect_and_take(
        harness, controller, {agent_id: head}, 2
    )

    assert events == []
    assert await _rows(harness, agent_id) == []


async def test_nothing_is_delivered_once_the_agent_left_the_room(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "gone")
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await harness.protocol.event_buffer.forget_room(
            session, agent_id=agent_id, room_id=room_id
        )
        await session.commit()
    head = await _head(harness, agent_id)

    _attached, events = await _connect_and_take(
        harness, controller, {agent_id: head}, 2
    )

    assert events == []
    assert await _rows(harness, agent_id) == []


async def test_a_deleted_agent_or_chat_takes_its_held_messages_with_it(
    harness: Harness,
) -> None:
    controller, other_agent, room_id = await _setup(harness)
    await _hold(harness, controller, other_agent, room_id, "first")
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await session.execute(delete(Room).where(Room.id == room_id))
        await session.commit()

    assert await _rows(harness, other_agent) == []
    second_room = await add_room(harness.session_factory, other_agent, name="b")
    await _hold(harness, controller, other_agent, second_room, "second")
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await AgentStore().delete(session, other_agent)
        await session.commit()

    assert await _rows(harness, other_agent) == []


async def test_an_agent_taken_off_its_device_has_the_room_told_plainly(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    async with harness.client() as client:
        removed = await client.delete(
            f"/gateway/management/agents/{agent_id}",
            cookies=cookies_for(controller.owner),
        )
    assert removed.status_code == 200, removed.text
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert [call["body"] for call in posts.calls] == [NOTICE_GENERIC]


async def test_deleting_the_senders_account_takes_their_held_messages(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    person = await _member_client(harness, room_id, SENDER, with_user=True)
    await _hold(harness, controller, agent_id, room_id, "mine")
    [row] = await _rows(harness, agent_id)
    assert row.sender_user_id == person.user_id

    async with harness.session_factory() as session:
        await session.execute(
            update(Client).where(Client.id == person.id).values(user_id=None)
        )
        await session.execute(
            delete(TenantMember).where(TenantMember.user_id == person.user_id)
        )
        await session.execute(delete(User).where(User.id == person.user_id))
        await session.commit()

    assert await _rows(harness, agent_id) == []


# ── Never silent: the room is told, and the team alerted ─────────────────────


@dataclass
class Posts:
    """What the sweep posted as the agent, by key; a key posted twice is one
    message, as `uq_messages_sender_client_txn` makes it."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    fail: int = 0
    member: bool = True
    # The room refuses every post for good, as a frozen or archived one does.
    refuse: bool = False
    tried: int = 0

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
        self.tried += 1
        if self.refuse:
            raise RoomReadOnly("room", "frozen")
        if self.fail:
            self.fail -= 1
            raise RuntimeError("the post failed")
        self.calls.append(
            {
                "agent_id": agent_id,
                "room_id": room_id,
                "body": body,
                "thread_root_id": thread_root_id,
                "key": client_txn_id,
            }
        )
        return "$posted" if self.member else None


async def _attach(harness: Harness, agent_id: str, cursor: int) -> dict[int, str]:
    """What a stream attaching the agent at `cursor` does with its held
    messages, and then sending each (`mark_sent`)."""
    held = WakeDeliveries(harness.session_factory, harness.protocol.event_buffer)
    owed = await held.deliver_on_attach(TENANT_ZERO_ID, agent_id, cursor)
    for delivery_id in owed.values():
        await held.mark_sent(TENANT_ZERO_ID, delivery_id)
    return owed


def _rebind(harness: Harness) -> Callable[[str, str], Awaitable[None]]:
    async def rebind(tenant_id: str, controller_id: str) -> None:
        await reconcile_controller_bindings(
            session_factory=harness.session_factory,
            definitions=AgentDefinitionStore(),
            controllers=AgentControllerStore(),
            presence=harness.protocol.connections.controllers,
            tenant_id=tenant_id,
            controller_id=controller_id,
        )

    return rebind


async def _cannot_heal(_tenant_id: str, _controller_id: str) -> None:
    """A re-read that doesn't help: the binding stays missing."""


def _sweeper(
    harness: Harness, posts: Posts, *, heals: bool = True
) -> WakeDeliverySweeper:
    return WakeDeliverySweeper(
        session_factory=harness.session_factory,
        presence=harness.protocol.connections.controllers,
        rebind=_rebind(harness) if heals else _cannot_heal,
        post_as_agent=posts,
        keyed_id_key=lambda: KEY,
        interval_seconds=1.0,
    )


def _ago(**delta: float) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


def _overdue() -> datetime:
    return datetime.now(UTC) + WAKE_DELIVERY_TIMEOUT + timedelta(seconds=1)


async def _machine_of(harness: Harness, controller: EnrolledController) -> str:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        machine_id = await session.scalar(
            select(MachineWorkspace.machine_id).where(
                MachineWorkspace.controller_id == controller.controller_id
            )
        )
    assert machine_id is not None
    return machine_id


async def _a21_open(harness: Harness) -> list[str]:
    async with harness.session_factory() as session:
        return [
            alert.target_id
            for alert in await open_alerts(session, [Condition.WAKE_DELIVERY_TIMEOUT])
        ]


async def _box_of(harness: Harness, machine_id: str) -> str:
    async with harness.session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
    assert machine is not None
    return box_keyed_id(KEY, machine)


async def test_a_box_that_never_starts_gets_the_room_told_and_the_team_alerted(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    held = await _hold(
        harness, controller, agent_id, room_id, "hello?", machine_id=machine_id
    )
    _box_asleep(harness, controller)
    posts = Posts()

    early = await _sweeper(harness, posts).sweep_once(datetime.now(UTC))
    assert (early.expired, posts.calls) == (0, [])

    result = await _sweeper(harness, posts).sweep_once(_overdue())

    assert result.expired == 1
    [key] = [call["key"] for call in posts.calls]
    assert posts.calls == [
        {
            "agent_id": agent_id,
            "room_id": room_id,
            "body": NOTICE_DEVICE_DIDNT_START,
            "thread_root_id": held.key,
            "key": key,
        }
    ]
    assert key.startswith("wake-timeout:")
    # Deleted at once, once the room was told.
    assert await _rows(harness, agent_id) == []
    # Never delivered late: its own event is gone, so a box that comes up
    # now isn't sent it after the room was told to send it again.
    assert await _own_events(harness, agent_id, held.key) == []
    assert await _a21_open(harness) == [await _box_of(harness, machine_id)]
    # And said once.
    await _sweeper(harness, posts).sweep_once(_overdue())
    assert len(posts.calls) == 1


async def test_a_connected_box_whose_agent_never_attached_says_so(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    async with harness.client() as client:
        await connect(client, controller)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert [call["body"] for call in posts.calls] == [NOTICE_AGENT_DIDNT_CONNECT]


async def test_an_agent_sent_it_that_never_started_a_turn_says_so(
    harness: Harness,
) -> None:
    """Sent, so kept: the person is told it's waiting, never asked to send
    it again."""
    controller, agent_id, room_id = await _setup(harness)
    held = await _hold(harness, controller, agent_id, room_id, "hello?")
    await _attach(harness, agent_id, 0)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert [call["body"] for call in posts.calls] == [NOTICE_NOT_STARTED_YET]
    assert "send" not in NOTICE_NOT_STARTED_YET
    assert await _own_events(harness, agent_id, held.key) == [held.seq]


async def test_a_reply_just_before_the_timeout_means_no_notice_and_clears_the_alert(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    posts = Posts()
    sweeper = _sweeper(harness, posts)
    await _hold(harness, controller, agent_id, room_id, "first", machine_id=machine_id)
    await sweeper.sweep_once(_overdue())
    assert await _a21_open(harness) != []

    await _hold(harness, controller, agent_id, room_id, "second", machine_id=machine_id)
    # Sent to the agent as its controller attached it.
    await _attach(harness, agent_id, 0)
    agent_client = await _agent_client(harness, agent_id)
    # Switch's own lines in the agent's name don't count as a reply.
    await _say_as(
        harness,
        room_id,
        agent_client,
        "My device was asleep",
        content={"body": "My device was asleep", "com.switch.auto_reply": True},
    )
    await sweeper.sweep_once(datetime.now(UTC))
    assert [row.state for row in await _rows(harness, agent_id)] == ["delivered"]
    await _say_as(harness, room_id, agent_client, "Here's the answer")

    await sweeper.sweep_once(_overdue())

    assert await _rows(harness, agent_id) == []
    assert len(posts.calls) == 1
    assert await _a21_open(harness) == []


async def test_a_turn_started_on_it_means_no_notice(harness: Harness) -> None:
    controller, agent_id, room_id = await _setup(harness)
    held = await _hold(harness, controller, agent_id, room_id, "think hard")
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=agent_id,
                session_id="s1",
                turn_id="t1",
                item_id="turn",
                kind="turn",
                revision=1,
                status="running",
                title="Working",
                text="",
                room_id=room_id,
                message_id=held.key,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert posts.calls == []
    assert await _rows(harness, agent_id) == []


async def test_a_line_that_fails_to_post_is_posted_on_the_next_pass_once(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    posts = Posts(fail=1)

    await _sweeper(harness, posts).sweep_once(_overdue())
    [row] = await _rows(harness, agent_id)
    assert (row.state, posts.calls) == ("notifying", [])

    await _sweeper(harness, posts).sweep_once(_overdue())
    await _sweeper(harness, posts).sweep_once(_overdue())

    assert await _rows(harness, agent_id) == []
    assert [call["key"] for call in posts.calls] == [notice_key(row.id)]


async def test_two_sweeps_at_once_tell_the_room_once(harness: Harness) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    posts = Posts()

    await asyncio.gather(
        _sweeper(harness, posts).sweep_once(_overdue()),
        _sweeper(harness, posts).sweep_once(_overdue()),
    )

    assert len(posts.calls) == 1


async def test_nobody_is_told_who_has_left_the_chat(harness: Harness) -> None:
    controller, agent_id, room_id = await _setup(harness)
    person = await _member_client(harness, room_id, SENDER)
    await _hold(harness, controller, agent_id, room_id, "secret")
    await _leave(harness, person, room_id)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert posts.calls == []
    assert await _rows(harness, agent_id) == []


# ── Helpers that make people and agents say things ────────────────────────────


@dataclass
class _Member:
    id: str
    user_id: str | None
    transport_user_id: str


async def _member_client(
    harness: Harness, room_id: str, transport_user_id: str, *, with_user: bool = False
) -> _Member:
    """A person in the room, as a Switch chat has them: a client and its
    membership, and their account when `with_user`."""
    user_id = None
    if with_user:
        user = await add_member(harness.session_factory, "grace")
        user_id = user.id
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        client = Client(
            transport_user_id=transport_user_id,
            display_name="Ada",
            type="human",
            user_id=user_id,
        )
        session.add(client)
        await session.flush()
        await session.execute(
            insert(ClientRoom).values(
                tenant_id=TENANT_ZERO_ID, client_id=client.id, room_id=room_id
            )
        )
        await session.commit()
        return _Member(client.id, user_id, transport_user_id)


def _box_asleep(harness: Harness, controller: EnrolledController) -> None:
    """The controller's connection is gone, as when its box sleeps."""
    presence = harness.protocol.connections.controllers
    conn = presence.current_connection(controller.controller_id)
    if conn is not None:
        presence.close_lapsed(conn)
    assert not presence.is_connected(controller.controller_id)


async def _leave(harness: Harness, person: _Member, room_id: str) -> None:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            delete(ClientRoom).where(
                ClientRoom.client_id == person.id, ClientRoom.room_id == room_id
            )
        )
        await session.commit()


async def _agent_client(harness: Harness, agent_id: str) -> Client:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        client = await session.scalar(
            select(Client)
            .join(Agent, Agent.client_id == Client.id)
            .where(Agent.id == agent_id)
        )
    assert client is not None
    return client


async def _say_as(
    harness: Harness,
    room_id: str,
    client: Client,
    body: str,
    *,
    content: dict[str, Any] | None = None,
) -> None:
    row = await say(
        harness.session_factory,
        room_id,
        body,
        sender=client.transport_user_id,
        content=content,
    )
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(type(row))
            .where(type(row).id == row.id)
            .values(sender_client_id=client.id)
        )
        await session.commit()


async def test_a_failure_delivering_held_messages_never_ends_the_stream(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    before = await _head(harness, agent_id)
    held = await _hold(harness, controller, agent_id, room_id, "still sent")

    async def broken(self: WakeDeliveries, *_args: Any) -> None:
        raise RuntimeError("the held messages can't be read")

    monkeypatch.setattr(WakeDeliveries, "deliver_on_attach", broken)

    attached, events = await _connect_and_take(
        harness, controller, {agent_id: before}, 3
    )

    assert attached["from_seq"] == before
    assert [e["seq"] for e in events] == [held.seq]


# ── Review fixes ──────────────────────────────────────────────────────────────


async def test_an_attach_waits_for_a_sweep_holding_the_row_then_delivers(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    held = await _hold(harness, controller, agent_id, room_id, "wait for me")
    past_it = await _head(harness, agent_id)
    attach = WakeDeliveries(harness.session_factory, harness.protocol.event_buffer)

    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as sweep:
        # A sweep's short transaction, holding the row.
        await sweep.execute(select(WakeDelivery).with_for_update())
        attaching = asyncio.create_task(
            attach.deliver_on_attach(TENANT_ZERO_ID, agent_id, past_it)
        )
        await asyncio.sleep(0.5)
        assert not attaching.done()
        await sweep.commit()
    for delivery_id in (await asyncio.wait_for(attaching, 10)).values():
        await attach.mark_sent(TENANT_ZERO_ID, delivery_id)

    [row] = await _rows(harness, agent_id)
    assert row.state == "delivered" and row.delivered_seq is not None
    assert await _own_events(harness, agent_id, held.key) == [row.delivered_seq]


async def test_an_agent_the_controller_stops_naming_is_not_sent_what_it_took(
    harness: Harness,
) -> None:
    """The replay for an agent the controller didn't name reaches back only
    to when the controller went down, never to the cursor its last
    connection recorded: what it took since isn't sent again."""
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    before = await _head(harness, agent_id)
    row = await say(harness.session_factory, room_id, "already answered")
    taken = await harness.protocol.event_buffer.enqueue(
        TENANT_ZERO_ID,
        agent_id,
        room_id,
        _message(room_id, "already answered", message_id=row.transport_event_id),
        room_seq=row.seq,
        message_key=row.transport_event_id,
    )
    _attached, events = await _connect_and_take(
        harness, controller, {agent_id: before}, 3
    )
    assert [e["seq"] for e in events] == [taken]
    await _set_last_seen(harness, controller.controller_id, datetime.now(UTC))

    attached, events = await _connect_and_take(harness, controller, {}, 2)

    assert attached["from_seq"] == taken
    assert events == []


async def _stop_box(harness: Harness, machine_id: str, reason: str) -> None:
    async with harness.session_factory() as session:
        await session.execute(
            update(CloudMachine)
            .where(CloudMachine.id == machine_id)
            .values(desired_state="stopped", stop_reason=reason)
        )
        await session.commit()


@pytest.mark.parametrize(
    ("reason", "line"),
    [
        (
            "owner",
            "My device, **laptop**, is stopped, so I can't answer. My owner can "
            "start it again in Switch Console.",
        ),
        (
            "admin",
            "My device, **laptop**, was stopped by a server administrator, so "
            "I can't answer until they release it.",
        ),
    ],
)
async def test_a_box_stopped_while_the_message_waited_gets_its_stop_line(
    harness: Harness, reason: str, line: str
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    await _hold(harness, controller, agent_id, room_id, "hello?", machine_id=machine_id)
    await _stop_box(harness, machine_id, reason)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert [call["body"] for call in posts.calls] == [line]


async def test_a_box_waiting_for_room_is_given_longer(harness: Harness) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    await _hold(harness, controller, agent_id, room_id, "hello?", machine_id=machine_id)
    async with harness.session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        machine.heartbeat = {"waiting_for_room": {"revision": machine.revision}}
        await session.commit()
    _box_asleep(harness, controller)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())
    assert posts.calls == []

    later = datetime.now(UTC) + wake_deliveries.WAKE_ROOM_TIMEOUT + timedelta(seconds=1)
    await _sweeper(harness, posts).sweep_once(later)
    assert [call["body"] for call in posts.calls] == [NOTICE_DEVICE_DIDNT_START]


async def test_a_later_unrelated_reply_never_counts_for_a_message_not_yet_sent(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    held = await _hold(harness, controller, agent_id, room_id, "never sent")
    agent_client = await _agent_client(harness, agent_id)
    await _say_as(harness, room_id, agent_client, "an answer to something else")
    past_it = await _head(harness, agent_id)

    await _attach(harness, agent_id, past_it)

    [row] = await _rows(harness, agent_id)
    assert row.state == "delivered" and row.delivered_seq is not None
    assert await _own_events(harness, agent_id, held.key) == [row.delivered_seq]


async def test_a_later_unrelated_reply_never_settles_a_pending_message(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "never sent")
    agent_client = await _agent_client(harness, agent_id)
    await _say_as(harness, room_id, agent_client, "an answer to something else")
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert len(posts.calls) == 1


async def test_held_messages_for_one_agent_are_capped(harness: Harness) -> None:
    controller, agent_id, room_id = await _setup(harness)
    for n in range(23):
        await _hold(harness, controller, agent_id, room_id, f"m{n}")

    assert len(await _rows(harness, agent_id)) == 20


async def _a22_open(harness: Harness) -> list[str]:
    async with harness.session_factory() as session:
        return [
            alert.target_id
            for alert in await open_alerts(session, [Condition.AGENT_NOT_BOUND])
        ]


async def test_an_agent_placed_on_a_connected_box_but_not_bound_raises_a22(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, agent_id, _room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    presence = harness.protocol.connections.controllers
    binding = presence.binding(agent_id)
    assert binding is not None
    sweeper = _sweeper(harness, Posts(), heals=False)
    assert await sweeper.check_unbound(datetime.now(UTC)) == []

    presence.unbind(agent_id, "unassigned")
    monkeypatch.setattr(wake_deliveries, "UNBOUND_ALERT_AFTER", timedelta(0))
    # Seen once, and read again: paged only if still unbound at the next check.
    assert await sweeper.check_unbound(datetime.now(UTC)) == []
    overdue = await sweeper.check_unbound(datetime.now(UTC))

    assert overdue == [(agent_id, controller.controller_id)]
    assert await _a22_open(harness) == [await _box_of(harness, machine_id)]

    presence.bind(binding)
    assert await sweeper.check_unbound(datetime.now(UTC)) == []
    assert await _a22_open(harness) == []


# ── QA fixes ──────────────────────────────────────────────────────────────────


async def _freeze(harness: Harness, room_id: str) -> None:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(Room).where(Room.id == room_id).values(archived_at=datetime.now(UTC))
        )
        await session.commit()


async def test_a_frozen_or_archived_room_gets_nothing_and_leaves_the_sweep(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    await _freeze(harness, room_id)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert posts.tried == 0
    assert await _rows(harness, agent_id) == []


async def test_nothing_is_delivered_into_a_frozen_or_archived_room(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    held = await _hold(harness, controller, agent_id, room_id, "hello?")
    await _freeze(harness, room_id)
    past_it = await _head(harness, agent_id)

    await _attach(harness, agent_id, past_it)

    assert await _rows(harness, agent_id) == []
    assert await _own_events(harness, agent_id, held.key) == []


async def test_a_room_that_refuses_the_line_for_good_is_settled_once(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    posts = Posts(refuse=True)

    await _sweeper(harness, posts).sweep_once(_overdue())
    await _sweeper(harness, posts).sweep_once(_overdue())

    assert posts.tried == 1
    assert await _rows(harness, agent_id) == []


async def test_no_held_message_stays_open_past_its_maximum_age(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    posts = Posts(fail=1000)

    await _sweeper(harness, posts).sweep_once(_overdue())
    assert [row.state for row in await _rows(harness, agent_id)] == ["notifying"]

    much_later = datetime.now(UTC) + wake_deliveries.MAX_OPEN_AGE + timedelta(seconds=1)
    await _sweeper(harness, posts).sweep_once(much_later)

    assert await _rows(harness, agent_id) == []


async def test_hosted_agents_turned_off_while_it_waited_gets_that_line(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    await _hold(harness, controller, agent_id, room_id, "hello?", machine_id=machine_id)
    async with harness.session_factory() as session:
        await session.execute(
            update(TenantMember)
            .where(TenantMember.user_id == controller.owner.id)
            .values(hosted_enabled=False)
        )
        await session.commit()
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert [call["body"] for call in posts.calls] == [
        "Hosted agents are turned off for my owner, so I can't answer. This "
        "message won't be answered later. Ask your workspace admin to turn them "
        "back on."
    ]


async def test_a_suspended_owner_gets_the_pause_line_and_nothing_delivered(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    held = await _hold(harness, controller, agent_id, room_id, "hello?")
    async with harness.session_factory() as session:
        await session.execute(
            update(User)
            .where(User.id == controller.owner.id)
            .values(suspended_at=datetime.now(UTC), suspended_by_role="operator")
        )
        await session.commit()
    past_it = await _head(harness, agent_id)
    await _attach(harness, agent_id, past_it)
    assert await _own_events(harness, agent_id, held.key) == []
    posts = Posts()

    # Said at once, not at the timeout: it won't be answered.
    await _sweeper(harness, posts).sweep_once(datetime.now(UTC))

    assert [call["body"] for call in posts.calls] == [
        "Switch has paused hosted agents for my owner, so I can't answer. "
        "This message won't be answered later. Contact your workspace admin."
    ]
    assert await _own_events(harness, agent_id, held.key) == []
    assert await _rows(harness, agent_id) == []


async def test_the_unbound_paging_line_is_logged_once_a_spell(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    controller, agent_id, _room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    presence = harness.protocol.connections.controllers
    binding = presence.binding(agent_id)
    assert binding is not None
    presence.unbind(agent_id, "unassigned")
    monkeypatch.setattr(wake_deliveries, "UNBOUND_ALERT_AFTER", timedelta(0))
    sweeper = _sweeper(harness, Posts(), heals=False)

    with caplog.at_level("WARNING", logger=wake_deliveries.__name__):
        for _ in range(3):
            await sweeper.check_unbound(datetime.now(UTC))
        presence.bind(binding)
        await sweeper.check_unbound(datetime.now(UTC))

    paged = [
        r
        for r in caplog.records
        if wake_deliveries.UNBOUND_ALERT_WORDS in r.getMessage()
    ]
    assert len(paged) == 1
    assert any("bound to controller" in r.getMessage() for r in caplog.records)


async def test_a_lost_bind_signal_is_healed_within_one_check_without_a_page(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """What #2858 suspected: the signal that binds an agent to its box's
    controller lost. The check reads the controller's bindings again first,
    so the agent is bound at once and nobody is paged."""
    controller, agent_id, _room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    presence = harness.protocol.connections.controllers
    presence.unbind(agent_id, "unassigned")
    monkeypatch.setattr(wake_deliveries, "UNBOUND_ALERT_AFTER", timedelta(0))
    sweeper = _sweeper(harness, Posts())

    with caplog.at_level("WARNING", logger=wake_deliveries.__name__):
        assert await sweeper.check_unbound(datetime.now(UTC)) == []
        binding = presence.binding(agent_id)
        assert binding is not None
        assert binding.controller_id == controller.controller_id
        assert await sweeper.check_unbound(datetime.now(UTC)) == []

    assert not [
        r
        for r in caplog.records
        if wake_deliveries.UNBOUND_ALERT_WORDS in r.getMessage()
    ]
    assert await _a22_open(harness) == []


# ── Second review ─────────────────────────────────────────────────────────────


async def _suspend_owner(harness: Harness, controller: EnrolledController) -> None:
    async with harness.session_factory() as session:
        await session.execute(
            update(User)
            .where(User.id == controller.owner.id)
            .values(suspended_at=datetime.now(UTC), suspended_by_role="operator")
        )
        await session.commit()


@pytest.mark.parametrize("why", ["sender_left", "room_frozen", "owner_suspended"])
async def test_a_stopped_message_never_reaches_a_stream_attaching_below_it(
    harness: Harness, why: str
) -> None:
    """Stopped for an access reason, the message's own event goes with the
    row: a controller resuming from below it is sent nothing."""
    controller, agent_id, room_id = await _setup(harness)
    person = await _member_client(harness, room_id, SENDER)
    before = await _head(harness, agent_id)
    held = await _hold(harness, controller, agent_id, room_id, "not for you now")
    if why == "sender_left":
        await _leave(harness, person, room_id)
    elif why == "room_frozen":
        await _freeze(harness, room_id)
    else:
        await _suspend_owner(harness, controller)

    attached, events = await _connect_and_take(
        harness, controller, {agent_id: before}, 2
    )

    assert attached["from_seq"] == before
    assert events == []
    assert await _own_events(harness, agent_id, held.key) == []


@pytest.mark.parametrize("why", ["sender_left", "room_frozen"])
async def test_the_sweep_drops_a_stopped_messages_own_event_too(
    harness: Harness, why: str
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    person = await _member_client(harness, room_id, SENDER)
    held = await _hold(harness, controller, agent_id, room_id, "not for you now")
    if why == "sender_left":
        await _leave(harness, person, room_id)
    else:
        await _freeze(harness, room_id)

    await _sweeper(harness, Posts()).sweep_once(datetime.now(UTC))

    assert await _rows(harness, agent_id) == []
    assert await _own_events(harness, agent_id, held.key) == []


async def test_one_poisoned_row_does_not_stop_the_workspaces_sweep(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    poisoned = await _hold(harness, controller, agent_id, room_id, "poisoned")
    await _hold(harness, controller, agent_id, room_id, "fine")
    real_taken = wake_deliveries._taken

    async def taken(session: Any, row: WakeDelivery, *, sent: bool) -> bool:
        if row.message_key == poisoned.key:
            raise RuntimeError("a row that can't be read")
        return await real_taken(session, row, sent=sent)

    monkeypatch.setattr(wake_deliveries, "_taken", taken)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(_overdue())

    assert len(posts.calls) == 1
    [left] = await _rows(harness, agent_id)
    assert left.message_key == poisoned.key and left.state == "pending"


async def test_a_message_sent_late_gets_its_own_grace_and_one_answer(
    harness: Harness,
) -> None:
    """Held at 0 s, handed to the agent at 110 s, started at 125 s: past the
    first two minutes, but within its grace from the handover, so no notice
    and nothing taken from it."""
    controller, agent_id, room_id = await _setup(harness)
    held = await _hold(
        harness,
        controller,
        agent_id,
        room_id,
        "slow one",
        at=datetime.now(UTC) - timedelta(seconds=110),
    )
    await _attach(harness, agent_id, 0)
    posts = Posts()

    await _sweeper(harness, posts).sweep_once(datetime.now(UTC) + timedelta(seconds=11))
    assert posts.calls == []
    assert await _own_events(harness, agent_id, held.key) == [held.seq]

    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=agent_id,
                session_id="s1",
                turn_id="t1",
                item_id="turn",
                kind="turn",
                revision=1,
                status="running",
                title="Working",
                text="",
                room_id=room_id,
                message_id=held.key,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()
    await _sweeper(harness, posts).sweep_once(datetime.now(UTC) + timedelta(seconds=15))

    assert posts.calls == []
    assert await _rows(harness, agent_id) == []
    assert await _own_events(harness, agent_id, held.key) == [held.seq]


async def test_a_held_message_is_delivered_only_once_sent(harness: Harness) -> None:
    """Attached but lost with its socket before it was sent: still pending,
    so the next attach looks at it again."""
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")
    held = WakeDeliveries(harness.session_factory, harness.protocol.event_buffer)

    owed = await held.deliver_on_attach(TENANT_ZERO_ID, agent_id, 0)
    [row] = await _rows(harness, agent_id)
    assert (row.state, row.delivered_at) == ("pending", None)

    again = await held.deliver_on_attach(TENANT_ZERO_ID, agent_id, 0)
    assert again == owed
    await held.mark_sent(TENANT_ZERO_ID, next(iter(again.values())))
    [row] = await _rows(harness, agent_id)
    assert row.state == "delivered" and row.delivered_at is not None


async def test_the_cap_is_per_room_race_safe_and_drops_the_message(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    other_room = await add_room(harness.session_factory, agent_id, name="other")
    rows = [
        await say(harness.session_factory, room_id, f"m{n}", sender=SENDER)
        for n in range(25)
    ]
    for row in rows:
        await harness.protocol.event_buffer.enqueue(
            TENANT_ZERO_ID,
            agent_id,
            room_id,
            _message(room_id, row.body or "", message_id=row.transport_event_id),
            room_seq=row.seq,
            message_key=row.transport_event_id,
        )

    async def hold(row: Any) -> str:
        return await record_held(
            harness.session_factory,
            tenant_id=TENANT_ZERO_ID,
            agent_id=agent_id,
            room_id=room_id,
            message_key=row.transport_event_id,
            room_seq=row.seq,
            reply_thread_root=None,
            sender=SENDER,
            controller_id=controller.controller_id,
            machine_id=None,
            cause="waking",
            now=datetime.now(UTC),
        )

    results = await asyncio.gather(*(hold(row) for row in rows))

    assert results.count("held") == 20 and results.count("over_cap") == 5
    refused = [row for row, result in zip(rows, results) if result == "over_cap"]
    for row in refused:
        assert await _own_events(harness, agent_id, row.transport_event_id) == []
    # Another room's are counted on their own.
    assert (await _hold(harness, controller, agent_id, other_room, "elsewhere")).seq > 0
    assert len(await _rows(harness, agent_id)) == 21


async def test_a_built_in_permission_error_is_tried_again(harness: Harness) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")

    class FileRefusal(Posts):
        async def __call__(self, *args: Any, **kwargs: Any) -> str | None:
            self.tried += 1
            raise PermissionError("a file the process couldn't open")

    posts = FileRefusal()
    await _sweeper(harness, posts).sweep_once(_overdue())
    await _sweeper(harness, posts).sweep_once(_overdue())

    assert posts.tried == 2
    assert [row.state for row in await _rows(harness, agent_id)] == ["notifying"]


async def test_a22_ignores_agents_turned_off_or_suspended(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, agent_id, _room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    presence = harness.protocol.connections.controllers
    presence.unbind(agent_id, "unassigned")
    async with harness.session_factory() as session:
        await session.execute(
            update(Agent)
            .where(Agent.id == agent_id)
            .values(suspended_at=datetime.now(UTC), suspended_by_role="admin")
        )
        await session.commit()
    monkeypatch.setattr(wake_deliveries, "UNBOUND_ALERT_AFTER", timedelta(0))
    sweeper = _sweeper(harness, Posts(), heals=False)

    await sweeper.check_unbound(datetime.now(UTC))

    assert await sweeper.check_unbound(datetime.now(UTC)) == []


async def _turn(
    harness: Harness,
    agent_id: str,
    room_id: str,
    turn_id: str,
    at: datetime | None = None,
) -> None:
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=agent_id,
                session_id="s1",
                turn_id=turn_id,
                item_id="turn",
                kind="turn",
                revision=1,
                status="running",
                title="Working",
                text="",
                room_id=room_id,
                message_id=f"message for {turn_id}",
                occurred_at=at or datetime.now(UTC),
                created_at=at or datetime.now(UTC),
            )
        )
        await session.commit()


async def test_a22_is_cleared_by_any_process_holding_the_box(harness: Harness) -> None:
    controller, _agent_id, _room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    box = await _box_of(harness, await _machine_of(harness, controller))
    await apply_alert(
        harness.session_factory,
        Verdict(Condition.AGENT_NOT_BOUND, box, True, 1),
        datetime.now(UTC) - timedelta(minutes=1),
    )

    # A process that never raised it, with every agent bound.
    await _sweeper(harness, Posts()).check_unbound(datetime.now(UTC))

    assert await _a22_open(harness) == []


async def test_a21_clears_only_once_the_agent_that_timed_out_takes_a_message(
    harness: Harness,
) -> None:
    """A box with two agents: the other one working doesn't hide the one
    whose message timed out."""
    controller, broken, room_id = await _setup(harness)
    async with harness.client() as client:
        other = await place_agent(client, controller, name="helper")
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    await _hold(harness, controller, broken, room_id, "hello?", machine_id=machine_id)
    sweeper = _sweeper(harness, Posts())
    await sweeper.sweep_once(_overdue())
    assert await _a21_open(harness) == [await _box_of(harness, machine_id)]

    # The sweep ran at an overdue clock; turns come after it.
    later = _overdue() + timedelta(seconds=5)
    await _turn(harness, other, room_id, "t-other", later)
    await sweeper.check_unbound(later)
    assert await _a21_open(harness) != []

    await _turn(harness, broken, room_id, "t-broken", later)
    await sweeper.check_unbound(later)
    assert await _a21_open(harness) == []


async def test_every_step_runs_as_the_row_level_security_role(
    harness: Harness, rls_harness: RLSHarness
) -> None:
    """Holding, delivering, settling, telling the room and the unbound check,
    each on a session as the role the policies apply to, not as the owner."""
    restricted = rls_harness.restricted
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    for body in ("first", "second"):
        row = await say(harness.session_factory, room_id, body, sender=SENDER)
        await harness.protocol.event_buffer.enqueue(
            TENANT_ZERO_ID,
            agent_id,
            room_id,
            _message(room_id, body, message_id=row.transport_event_id),
            room_seq=row.seq,
            message_key=row.transport_event_id,
        )
        assert (
            await record_held(
                restricted,
                tenant_id=TENANT_ZERO_ID,
                agent_id=agent_id,
                room_id=room_id,
                message_key=row.transport_event_id,
                room_seq=row.seq,
                reply_thread_root=row.transport_event_id,
                sender=SENDER,
                controller_id=controller.controller_id,
                machine_id=machine_id,
                cause="waking",
                now=datetime.now(UTC),
            )
            == "held"
        )
    past_them = await _head(harness, agent_id)
    held = WakeDeliveries(restricted, harness.protocol.event_buffer)
    owed = await held.deliver_on_attach(TENANT_ZERO_ID, agent_id, past_them)
    assert len(owed) == 2
    await held.mark_sent(TENANT_ZERO_ID, next(iter(owed.values())))
    posts = Posts()
    sweeper = WakeDeliverySweeper(
        session_factory=restricted,
        presence=harness.protocol.connections.controllers,
        post_as_agent=posts,
        keyed_id_key=lambda: KEY,
        rebind=_rebind(harness),
        interval_seconds=1.0,
    )

    await sweeper.sweep_once(_overdue() + timedelta(minutes=3))
    await sweeper.check_unbound(datetime.now(UTC))

    assert len(posts.calls) == 2
    assert await _rows(harness, agent_id) == []
    assert await _a21_open(harness) == [await _box_of(harness, machine_id)]


async def test_a_failing_age_cleanup_still_lets_the_pass_run(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _hold(harness, controller, agent_id, room_id, "hello?")

    async def broken(*_args: Any) -> int:
        raise RuntimeError("the age cleanup failed")

    sweeper = _sweeper(harness, Posts())
    monkeypatch.setattr(sweeper, "_drop_too_old", broken)
    posts = sweeper._post_as_agent

    await sweeper.sweep_once(_overdue())

    assert isinstance(posts, Posts) and len(posts.calls) == 1


async def test_a21_clears_after_a_restart_when_a_later_message_is_taken(
    harness: Harness,
) -> None:
    """The process that raised A21 is gone: a fresh one (a restart, or
    another replica) has no record of which agent it was for, and clears it
    once a later held message on the box is taken."""
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    await _hold(harness, controller, agent_id, room_id, "first", machine_id=machine_id)
    await _sweeper(harness, Posts()).sweep_once(_overdue())
    assert await _a21_open(harness) == [await _box_of(harness, machine_id)]

    later = await _hold(
        harness, controller, agent_id, room_id, "second", machine_id=machine_id
    )
    await _attach(harness, agent_id, 0)
    await _turn(harness, agent_id, room_id, "t-second")
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(AgentSessionActivityItem)
            .where(AgentSessionActivityItem.turn_id == "t-second")
            .values(message_id=later.key)
        )
        await session.commit()

    restarted = _sweeper(harness, Posts())
    await restarted.sweep_once(_overdue() + timedelta(seconds=5))

    assert await _a21_open(harness) == []


async def test_a21_clears_after_a_restart_when_any_agent_on_the_box_starts(
    harness: Harness,
) -> None:
    controller, agent_id, room_id = await _setup(harness)
    await _on_cloud_machine(harness, controller, last_seen_at=_ago(minutes=40))
    machine_id = await _machine_of(harness, controller)
    await _hold(harness, controller, agent_id, room_id, "first", machine_id=machine_id)
    await _sweeper(harness, Posts()).sweep_once(_overdue())
    later = _overdue() + timedelta(seconds=5)
    await _turn(harness, agent_id, room_id, "t-after", later)

    await _sweeper(harness, Posts()).check_unbound(later)

    assert await _a21_open(harness) == []

"""One process listens for a collaboration bridge; every other runs it quietly.

Against real PostgreSQL, two "processes" on one database, each wired the way
`main` wires one for bridges: its own message listener and signal bus, process
lease, ownership and cursor writer, client lifecycle, room service and bridge
lifecycle. Both run the bridge. The platform here (`Platform`) is the one
messaging service both copies talk to: it knows which copies listen to it and
records what is posted to it, so a test can say that a reply reached the
channel once and that only one process holds the connection.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable, Collection
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import ChannelMembers, InboundMessage
from switch_core.clients import workspace_consumer
from switch_core.db.models import (
    TENANT_ZERO_ID,
    BridgeMessageMap,
    Client,
    CollaborationBridge,
    ExternalUser,
    Message,
    User,
)
from switch_core.db.stores.erasure_store import ErasureStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.retention.erasure import ErasureService
from switch_core.room_service import RoomCreateConfig
from switch_core.tenant_context import tenant_scope
from tests.switch_core.bridges.collaboration.bridge_processes import (
    CHANNEL,
    LOUD_CHAT,
    READING_CHAT,
    TIMEOUT,
    Bridge,
    Chat,
    Platform,
    Process,
    ReadingChat,
    add_bridge,
    inbound_post,
    process_on,
    say_in_room,
)


class _PublisherThatFailsToStop:
    """A bridge's session-activity publisher whose stop raises. Stands in for
    anything that can go wrong as a bridge stops, before its adapter does.
    It can be swapped in while the bridge is still starting: the adapter
    listens before the bridge starts its publisher, so `start` has to work."""

    def start(self) -> None:
        pass

    async def stop(self) -> None:
        raise RuntimeError("the publisher's task had died")


@pytest.fixture
def platform() -> AsyncIterator[Platform] | Any:
    platform = Platform()
    Chat.platform = platform
    return platform


@pytest.fixture
async def bridge(session_factory: async_sessionmaker[AsyncSession]) -> Bridge:
    """A bridge on the fake platform carrying one room, bridged to `CHANNEL`,
    and someone in the room whose messages the bridge relays out."""
    return await add_bridge(session_factory)


@pytest.fixture
async def processes(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[list[Process]]:
    started: list[Process] = []
    try:
        yield started
    finally:
        for process in started:
            await process.stop()


async def _boot_two(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
    processes: list[Process],
) -> tuple[Process, Process]:
    for _ in range(2):
        process = await process_on(postgres_url, session_factory)
        processes.append(process)
        await process.boot()
    # The first balance of each cannot see the other; balance once more now
    # that both leases are there, as the interval would.
    for process in processes:
        await process.ownership.balance()
    for process in processes:
        await process.settled()
    return processes[0], processes[1]


def _holder(two: tuple[Process, Process], bridge_id: str) -> tuple[Process, Process]:
    a, b = two
    holders = [p for p in (a, b) if p.bridges.holds(bridge_id)]
    assert len(holders) == 1
    return (a, b) if holders[0] is a else (b, a)


async def _eventually(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(TIMEOUT):
        while not check():
            await asyncio.sleep(0.02)


async def _posted(platform: Platform, count: int) -> list[str]:
    await _eventually(lambda: len(platform.posts) >= count)
    # Long enough for a second relay, had there been one, to have posted.
    await asyncio.sleep(0.5)
    return platform.posted()


async def _room_bodies(
    session_factory: async_sessionmaker[AsyncSession], room_id: str, sender: str
) -> list[str | None]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Message.body)
                .where(
                    Message.room_id == room_id,
                    Message.sender_id == sender,
                    Message.event_type == "m.room.message",
                )
                .order_by(Message.seq)
            )
        ).all()
    return list(rows)


async def _erase_through(
    process: Process,
    session_factory: async_sessionmaker[AsyncSession],
    platform: Platform,
    bridge: Bridge,
    *,
    user_id: str,
) -> str:
    """Someone writes, and is then erased by `process`, as a workspace admin's
    request is worked by whichever process claims it. Returns the client
    the erasure deleted."""
    await platform.say(user_id=user_id, text="before", ref=f"{user_id}-before")
    async with session_factory() as session:
        person = (
            await session.scalars(
                select(ExternalUser).where(ExternalUser.bridge_id == bridge.bridge_id)
            )
        ).one()
        owner = User(
            name=f"owner-{uuid.uuid4().hex[:6]}",
            email=f"{uuid.uuid4().hex[:6]}@example.invalid",
            role="user",
        )
        session.add(owner)
        await session.flush()
        await ErasureStore().queue(
            session,
            external_user_ids=[person.id],
            former_sender_ids=[],
            member_client_ids=[],
            requested_by_user_id=owner.id,
        )
        await session.commit()
        erased_client = person.client_id

    finished = await ErasureService(
        session_factory, process.clients, process.bridges
    ).work_once(datetime.now(UTC))

    assert finished is not None and finished.state == "done", finished
    assert platform.forgotten == [user_id]
    async with session_factory() as session:
        assert await session.get(Client, erased_client) is None
    return erased_client


class TestOneConnection:
    async def test_one_process_listens_and_the_other_runs_quietly(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        # A bridge connects in its own task, after it is started.
        await _eventually(lambda: len(platform.listening) == 1)
        await asyncio.sleep(0.5)
        assert len(platform.listening) == 1
        held = holder.bridges.get(bridge.bridge_id)
        copy = quiet.bridges.get(bridge.bridge_id)
        assert held is not None and held.active
        assert copy is not None and not copy.active
        assert platform.listening == [held.adapter]


class TestHandingOver:
    async def test_the_next_holder_resumes_with_no_repeat_and_no_gap(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await say_in_room(session_factory, bridge, "one")
        await _posted(platform, 1)

        await holder.stop()
        # Said while no process listens for the bridge.
        await say_in_room(session_factory, bridge, "two")
        await other.ownership.balance()
        await say_in_room(session_factory, bridge, "three")

        assert await _posted(platform, 3) == ["one", "two", "three"]
        assert other.bridges.holds(bridge.bridge_id)
        assert len(platform.listening) == 1
        # The next holder finds the channel told already.
        assert platform.connection_notices == [CHANNEL]

    async def test_a_refused_post_still_being_tried_is_posted_by_the_next_holder(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(workspace_consumer, "RETRY_RELAY_AFTER_SECONDS", (60.0,))
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        platform.refusing = 1
        await say_in_room(session_factory, bridge, "one")
        await say_in_room(session_factory, bridge, "two")
        await asyncio.sleep(0.5)
        assert platform.posted() == []

        await holder.stop()
        await other.ownership.balance()

        assert await _posted(platform, 2) == ["one", "two"]

    async def test_a_bridge_that_fails_to_stop_still_closes_its_connection(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """The hand-over's stop raised before it reached the adapter. The
        lease is let go of all the same, so the connection is closed first:
        the next holder's must not run beside it."""
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None
        await _eventually(lambda: platform.listening == [held.adapter])
        held._activity_publisher = _PublisherThatFailsToStop()  # type: ignore[assignment]

        # As `main` shuts a process down: its owned work, then its lease.
        await holder.ownership.stop()
        await holder.lease.stop()
        await other.ownership.balance()

        assert holder.bridges.get(bridge.bridge_id) is None
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None and taken.active
        await _eventually(lambda: platform.listening == [taken.adapter])

    async def test_what_the_last_holder_posted_is_not_posted_again(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """A holder that died after posting a message and before storing how
        far it had got leaves the message for the next holder to read again.
        Its claim on the post is what stops the second one."""
        posted = await say_in_room(session_factory, bridge, "posted before it died")
        async with session_factory() as session:
            session.add(
                BridgeMessageMap(
                    bridge_id=bridge.bridge_id,
                    external_channel_id=CHANNEL,
                    transport_event_id=posted,
                    external_post_id="post-from-the-last-holder",
                )
            )
            await session.commit()

        await _boot_two(postgres_url, session_factory, processes)
        await say_in_room(session_factory, bridge, "said after")

        assert await _posted(platform, 1) == ["said after"]

    async def test_a_post_the_last_holder_claimed_and_never_sent_is_posted(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """A holder that died between claiming a message and posting it
        leaves a claim with no post. The next holder reaches it once that
        holder's lease has lapsed, by when the claim is long past any post in
        flight, and posts it. A claim as fresh as a post in flight is left."""
        claims = {
            "claimed before it died": func.now() - timedelta(seconds=30),
            "claimed just now": func.now(),
        }
        for body, claimed_at in claims.items():
            event_id = await say_in_room(session_factory, bridge, body)
            async with session_factory() as session:
                session.add(
                    BridgeMessageMap(
                        bridge_id=bridge.bridge_id,
                        external_channel_id=CHANNEL,
                        transport_event_id=event_id,
                        external_post_id=None,
                        created_at=claimed_at,
                    )
                )
                await session.commit()

        await _boot_two(postgres_url, session_factory, processes)
        await say_in_room(session_factory, bridge, "said after")

        assert await _posted(platform, 2) == ["claimed before it died", "said after"]

    async def test_what_was_said_while_none_listened_is_read_back_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """On a platform that sends nothing again to a connection that was
        not open, the next holder reads back from shortly before the last
        one let go: what was said in between reaches the room, and what the
        last holder had heard is neither stored nor handled twice (a card
        answer, a Switch Trust check and its notice, an upload)."""
        handled: list[str] = []
        handle = CollaborationCore._handle_inbound_message

        async def counting(core: CollaborationCore, msg: InboundMessage) -> str | None:
            handled.append(msg.message_ref)
            return await handle(core, msg)

        monkeypatch.setattr(CollaborationCore, "_handle_inbound_message", counting)
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m2")
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)
        assert handled == ["m1", "m2"]
        await platform.say(user_id="U1", text="heard after", ref="m3")

        since = _read_back_by(platform, taken.adapter)
        assert since is not None and since < platform.history[0][0]
        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "missed",
            "heard after",
        ]

    async def test_a_bridge_turned_back_on_reads_nothing_back(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """What was said while a bridge was paused is not bridged in when it
        is turned back on: nobody wanted it heard."""
        await _reading(session_factory, bridge)
        await _boot_two(postgres_url, session_factory, processes)

        await _set_status(session_factory, bridge, "inactive")
        for process in processes:
            await process.bridges.reconcile_bridge(bridge.bridge_id)
        await _eventually(lambda: platform.listening == [])
        platform.say_unheard(user_id="U1", text="said while paused", ref="m1")
        await _set_status(session_factory, bridge, "active")
        for process in processes:
            await process.bridges.reconcile_bridge(bridge.bridge_id)
        await _eventually(lambda: len(platform.listening) == 1)
        await platform.say(user_id="U1", text="said once on", ref="m2")

        person = await _person(session_factory, bridge)
        await _eventually_bodies(session_factory, bridge, person, ["said once on"])
        holder = next(p for p in processes if p.bridges.holds(bridge.bridge_id))
        restarted = holder.bridges.get(bridge.bridge_id)
        assert restarted is not None
        await asyncio.sleep(0.5)
        assert _read_back_by(platform, restarted.adapter) is None
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "said once on"
        ]

    async def test_what_is_said_as_delivery_settles_is_read_back_again(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A post the platform did not yet deliver to the connection that
        just opened, said after the read-back, is read back once delivery has
        settled, and what both read-backs read is stored once."""
        monkeypatch.setattr(ReadingChat, "listening_settles_seconds", 0.5)
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)
        platform.say_undelivered(user_id="U1", text="said as it opened", ref="m2")
        await _eventually(
            lambda: (
                [r for r, _ in platform.read_backs if r is taken.adapter]
                == [taken.adapter, taken.adapter]
            )
        )

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "said as it opened",
        ]

    async def test_a_connection_up_before_the_bridge_starts_reads_its_channels(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """A shared connection can be listening before the bridge has loaded
        its channels; read back then, it would read none and be done."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        platform.up_before_start = True
        platform.say_unheard(user_id="U1", text="missed", ref="m2")
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "missed",
        ]

    async def test_a_live_message_waits_for_the_read_back_under_way(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """What was said while none listened reaches the room before what is
        said while it is read back."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await platform.say(user_id="U1", text="heard", ref="m1")
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m2")
        platform.read_back_gate = asyncio.Event()
        platform.reading_back.clear()
        await other.ownership.balance()
        await _eventually(platform.reading_back.is_set)

        live = asyncio.create_task(
            platform.say(user_id="U1", text="said meanwhile", ref="m3")
        )
        await asyncio.sleep(0.5)
        assert not live.done()
        platform.read_back_gate.set()
        await live

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "heard",
            "missed",
            "said meanwhile",
        ]

    async def test_a_live_message_said_while_it_waits_waits_too(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """A connection can deliver before the platform reads as listening,
        as an early bot's socket on Mattermost does: that message waits too."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m1")
        platform.live = False
        await other.ownership.balance()

        live = asyncio.create_task(
            platform.say(user_id="U1", text="said meanwhile", ref="m2")
        )
        await asyncio.sleep(0.5)
        assert not live.done()
        platform.live = True
        await live

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "missed",
            "said meanwhile",
        ]

    async def test_a_live_message_while_the_adapter_starts_waits_too(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """Discord delivers while its adapter is still starting, syncing its
        commands: what arrives then waits for the read-back too, which reads
        once the adapter has started."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m1")
        platform.start_gate = asyncio.Event()
        platform.reading_back.clear()
        await other.ownership.balance()
        await _eventually(lambda: bool(platform.listening))

        live = asyncio.create_task(
            platform.say(user_id="U1", text="said meanwhile", ref="m2")
        )
        await asyncio.sleep(0.5)
        assert not live.done()
        assert not platform.reading_back.is_set()
        platform.start_gate.set()
        await live

        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == [
            "missed",
            "said meanwhile",
        ]

    async def test_a_bridge_let_go_of_before_it_read_back_reads_back_as_it_stops(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """The next holder reads back only from when this one let go, so what
        was said before this one read back would be lost with it."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        platform.say_unheard(user_id="U1", text="missed", ref="m1")
        platform.live = False
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await asyncio.sleep(0.5)
        assert _read_back_by(platform, taken.adapter) is None

        await other.stop()

        assert _read_back_by(platform, taken.adapter) is not None
        person = await _person(session_factory, bridge)
        assert await _room_bodies(session_factory, bridge.room_id, person) == ["missed"]

    async def test_a_bridge_restarted_in_place_reads_nothing_back(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """Only a take-over knows since when nobody listened, and it reads
        back once: a restart of the bridge later reads nothing."""
        await _reading(session_factory, bridge)
        holder, other = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await holder.stop()
        await other.ownership.balance()
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        await _eventually(lambda: _read_back_by(platform, taken.adapter) is not None)

        await other.bridges.restart(bridge.bridge_id)
        restarted = other.bridges.get(bridge.bridge_id)
        assert restarted is not None and restarted is not taken
        await platform.say(user_id="U1", text="after the restart", ref="m1")
        await asyncio.sleep(0.5)

        assert _read_back_by(platform, restarted.adapter) is None


def _read_back_by(platform: Platform, adapter: PlatformAdapter) -> datetime | None:
    """When this copy of the bridge read back from, once it has."""
    return next(
        (since for reader, since in platform.read_backs if reader is adapter), None
    )


async def _reading(
    session_factory: async_sessionmaker[AsyncSession], bridge: Bridge
) -> None:
    """Put the bridge on the platform that does not deliver again."""
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge.bridge_id)
            .values(type=READING_CHAT)
        )
        await session.commit()


async def _set_status(
    session_factory: async_sessionmaker[AsyncSession], bridge: Bridge, status: str
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge.bridge_id)
            .values(status=status)
        )
        await session.commit()


async def _eventually_bodies(
    session_factory: async_sessionmaker[AsyncSession],
    bridge: Bridge,
    person: str,
    bodies: list[str],
) -> None:
    async with asyncio.timeout(TIMEOUT):
        while await _room_bodies(session_factory, bridge.room_id, person) != bodies:
            await asyncio.sleep(0.05)


async def _person(
    session_factory: async_sessionmaker[AsyncSession], bridge: Bridge
) -> str:
    """The one person who spoke on the bridge, as the room knows them."""
    async with session_factory() as session:
        people = (
            await session.scalars(
                select(ExternalUser.client_id).where(
                    ExternalUser.bridge_id == bridge.bridge_id
                )
            )
        ).all()
        assert len(people) == 1
        person = await session.get(Client, people[0])
    assert person is not None
    return person.transport_user_id


class TestChangesMadeElsewhere:
    async def test_an_edit_through_the_quiet_process_reaches_the_holder(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        # What the gateway's edit route does: store the config, then restart.
        async with session_factory() as session:
            await session.execute(
                update(CollaborationBridge)
                .where(CollaborationBridge.id == bridge.bridge_id)
                .values(connection_config={"token": "second"})
            )
            await session.commit()
        await quiet.bridges.restart(bridge.bridge_id)

        await _eventually(
            lambda: [chat.config.token for chat in platform.listening] == ["second"]
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None and held.active
        assert platform.listening == [held.adapter]

    async def test_what_a_bridge_learned_and_stored_restarts_no_copy(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """Teams stores the service URL and each channel's team as it learns
        them from traffic, in the bridge's config. That is not an edit: the
        re-check restarts no copy of the bridge for it."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        running = [p.bridges.get(bridge.bridge_id) for p in (holder, quiet)]

        await holder.bridges._persist_service_url(
            bridge.bridge_id, TENANT_ZERO_ID, "https://smba.example/emea/"
        )
        await holder.bridges._persist_channel_team(
            bridge.bridge_id, TENANT_ZERO_ID, "C9", "team-9"
        )
        for process in (holder, quiet):
            await process.bridges.reconcile_all()

        assert [p.bridges.get(bridge.bridge_id) for p in (holder, quiet)] == running

    async def test_a_default_team_a_bridge_changed_rebuilds_only_the_quiet_copy(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """A Teams bridge on the distributed app stores the first team it
        joins as its default team, and clears one it leaves. That is an edit:
        a copy still built from the old row would create channels in the wrong
        team, or none. The copy that made the change already runs with it, so
        it is left running."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        held = holder.bridges.get(bridge.bridge_id)

        async def change(expected: str | None, team_id: str | None) -> bool:
            copy = quiet.bridges.get(bridge.bridge_id)
            changed = await holder.bridges._write_default_team(
                bridge.bridge_id, TENANT_ZERO_ID, expected, team_id
            )
            for process in (holder, quiet):
                await process.bridges.reconcile_all()
            if changed:
                await _eventually(
                    lambda: quiet.bridges.get(bridge.bridge_id) is not copy
                )
                await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
            assert holder.bridges.get(bridge.bridge_id) is held
            return changed

        async def stored_team() -> object:
            async with session_factory() as session:
                stored = await session.get(CollaborationBridge, bridge.bridge_id)
            assert stored is not None
            return stored.connection_config.get("team_id")

        assert await change(None, "team-9")
        assert await stored_team() == "team-9"

        # A team joined later is not the default: the first one is kept.
        assert not await change(None, "team-10")
        assert await stored_team() == "team-9"

        assert await change("team-9", None)
        assert await stored_team() is None

    async def test_a_recheck_while_a_default_team_is_being_written_restarts_nothing(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A re-check in the holder's own process can read the row after the
        write has committed and before it has been recorded as the one the
        holder runs from. It is the holder's own write, so it restarts
        nothing."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        held = holder.bridges.get(bridge.bridge_id)
        committed = asyncio.Event()
        release = asyncio.Event()
        store = holder.bridges._bridge_store
        replace_team = store.replace_team

        async def replace_then_pause_after_commit(
            session: AsyncSession,
            bridge_id: str,
            *,
            expected: str | None,
            team_id: str | None,
        ) -> CollaborationBridge | None:
            written = await replace_team(
                session, bridge_id, expected=expected, team_id=team_id
            )
            commit = session.commit

            async def commit_then_pause() -> None:
                await commit()
                committed.set()
                await release.wait()

            session.commit = commit_then_pause  # type: ignore[method-assign]
            return written

        monkeypatch.setattr(store, "replace_team", replace_then_pause_after_commit)

        writing = asyncio.create_task(
            holder.bridges._write_default_team(
                bridge.bridge_id, TENANT_ZERO_ID, None, "team-9"
            )
        )
        await committed.wait()
        await holder.bridges.reconcile_bridge(bridge.bridge_id)
        assert holder.bridges.get(bridge.bridge_id) is held

        release.set()
        assert await writing
        await holder.bridges.reconcile_bridge(bridge.bridge_id)
        assert holder.bridges.get(bridge.bridge_id) is held

    async def test_a_bridge_removed_through_the_quiet_process_stops_listening(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        await quiet.bridges.remove(bridge.bridge_id)

        await _eventually(lambda: platform.listening == [])
        await _eventually(lambda: holder.bridges.get(bridge.bridge_id) is None)
        assert not holder.bridges.holds(bridge.bridge_id)

    async def test_a_room_bridged_through_the_quiet_process_is_relayed(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )

        with tenant_scope(TENANT_ZERO_ID):
            created = await quiet.bridges._room_service.create_room(
                RoomCreateConfig(
                    name="second",
                    description="",
                    bridge_id=bridge.bridge_id,
                    external_channel_id="C2",
                    channel_type="channel_public",
                    created_by_kind="system",
                )
            )
        async with session_factory() as session:
            await RoomStore().add_client(session, bridge.speaker_id, created.room.id)
            await session.commit()
        await say_in_room(
            session_factory, bridge, "in the new room", room_id=created.room.id
        )

        await _eventually(lambda: len(platform.posts) >= 1)
        assert platform.posts[0][0] == "C2"
        assert platform.posted() == ["in the new room"]


class TestPeopleOnThePlatform:
    async def test_a_person_minted_by_the_quiet_process_is_known_to_the_holder(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        copy = quiet.bridges.get(bridge.bridge_id)
        assert copy is not None
        # The copy comes up in its own task, after it is started.
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))

        # A webhook delivery reaching the quiet process: it mints the person.
        await copy.adapter.hear(  # type: ignore[attr-defined]
            inbound_post(user_id="U7", text="first words", ref="m1")
        )
        await say_in_room(session_factory, bridge, "answer")
        # The holder relays the room out: the person's own words are not
        # echoed back to them, though the holder never minted them.
        assert await _posted(platform, 1) == ["answer"]

        # Then the platform tells the holder about them: adopted, not minted
        # a second time.
        await platform.say(user_id="U7", text="second words", ref="m2")

        async with session_factory() as session:
            people = (
                await session.scalars(
                    select(ExternalUser.client_id).where(
                        ExternalUser.bridge_id == bridge.bridge_id
                    )
                )
            ).all()
            person = await session.get(Client, people[0])
        assert len(people) == 1 and person is not None
        assert await _room_bodies(
            session_factory, bridge.room_id, person.transport_user_id
        ) == ["first words", "second words"]
        assert platform.posted() == ["answer"]

    @pytest.mark.parametrize("still_running", [True, False])
    async def test_a_person_erased_through_the_quiet_process_is_heard_again(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
        still_running: bool,
    ) -> None:
        """The erasure ran where the bridge runs quietly, so only that copy
        forgot the person, and the holder still has their deleted client,
        running there or not. Their next message reaches the room all the
        same, from a client provisioned afresh."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        erased_client = await _erase_through(
            quiet, session_factory, platform, bridge, user_id="U7"
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None and held._human_actors["U7"] == erased_client
        if not still_running:
            await holder.clients.stop(erased_client)

        await platform.say(user_id="U7", text="after", ref="m2")

        async with session_factory() as session:
            person = (
                await session.scalars(
                    select(ExternalUser).where(
                        ExternalUser.bridge_id == bridge.bridge_id
                    )
                )
            ).one()
            client = await session.get(Client, person.client_id)
        assert person.client_id != erased_client and client is not None
        assert await _room_bodies(
            session_factory, bridge.room_id, client.transport_user_id
        ) == ["after"]
        assert holder.clients.get(erased_client) is None

    @pytest.mark.parametrize("still_running", [True, False])
    async def test_a_person_erased_through_the_quiet_process_is_not_made_again_by_a_member_listing(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
        monkeypatch: pytest.MonkeyPatch,
        still_running: bool,
    ) -> None:
        """The holder still remembers the erased person, so a member listing
        names them without a name, as one does for someone already known.
        That drops what the holder remembered and makes no one; their next
        message provisions them afresh, with their name."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        erased_client = await _erase_through(
            quiet, session_factory, platform, bridge, user_id="U7"
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None and held._human_actors["U7"] == erased_client
        if not still_running:
            await holder.clients.stop(erased_client)
        asked_knowing: list[set[str]] = []

        async def list_channel_members(
            channel_id: str, *, known_people: Collection[str] = ()
        ) -> ChannelMembers:
            known = set(known_people)
            asked_knowing.append(known)
            return ChannelMembers(
                members={"U7": "" if "U7" in known else "u7"}, complete=False
            )

        monkeypatch.setattr(held.adapter, "list_channel_members", list_channel_members)

        await held.sync_channel_members(CHANNEL)

        async with session_factory() as session:
            assert (
                await session.scalars(
                    select(ExternalUser).where(
                        ExternalUser.bridge_id == bridge.bridge_id
                    )
                )
            ).all() == []
        assert asked_knowing == [{"U7"}]
        assert "U7" not in held._human_actors
        assert holder.clients.get(erased_client) is None

        await platform.say(user_id="U7", text="after", ref="m2")

        async with session_factory() as session:
            person = (
                await session.scalars(
                    select(ExternalUser).where(
                        ExternalUser.bridge_id == bridge.bridge_id
                    )
                )
            ).one()
            client = await session.get(Client, person.client_id)
        assert person.external_username == "u7"
        assert client is not None and client.display_name == "u7"
        assert await _room_bodies(
            session_factory, bridge.room_id, client.transport_user_id
        ) == ["after"]

    async def test_a_known_person_listed_without_a_name_stays_known(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Someone filed but not running in the holder, listed without a name:
        their identity still stands, so it is neither dropped nor made again."""
        holder, _ = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None
        filed = await held.ensure_external_user(
            external_user_id="U8", external_username="u8"
        )
        await holder.clients.stop(filed.client_id)

        async def list_channel_members(
            channel_id: str, *, known_people: Collection[str] = ()
        ) -> ChannelMembers:
            return ChannelMembers(members={"U8": ""}, complete=False)

        monkeypatch.setattr(held.adapter, "list_channel_members", list_channel_members)

        await held.sync_channel_members(CHANNEL)

        assert held._human_actors["U8"] == filed.client_id
        async with session_factory() as session:
            people = (
                await session.scalars(
                    select(ExternalUser.client_id).where(
                        ExternalUser.bridge_id == bridge.bridge_id
                    )
                )
            ).all()
        assert people == [filed.client_id]

    async def test_a_person_erased_through_the_quiet_process_can_be_filed_again(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """Filing someone up front, as a claim does, goes past the holder's
        memory of the deleted client too."""
        holder, quiet = _holder(
            await _boot_two(postgres_url, session_factory, processes),
            bridge.bridge_id,
        )
        erased_client = await _erase_through(
            quiet, session_factory, platform, bridge, user_id="U7"
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None

        filed = await held.ensure_external_user(
            external_user_id="U7", external_username="u7"
        )

        assert filed.client_id != erased_client

    async def test_two_people_whose_names_read_alike_stay_two_people(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        """`ann.marie` and `ann-marie` sanitize to the same client localpart.
        The second to speak is a person of their own, not the first."""
        await _boot_two(postgres_url, session_factory, processes)

        await platform.say(user_id="Ann.Marie", text="from the first", ref="m1")
        await platform.say(user_id="Ann-Marie", text="from the second", ref="m2")

        async with session_factory() as session:
            people = dict(
                (
                    await session.execute(
                        select(ExternalUser.external_user_id, Client.transport_user_id)
                        .join(Client, Client.id == ExternalUser.client_id)
                        .where(ExternalUser.bridge_id == bridge.bridge_id)
                    )
                )
                .tuples()
                .all()
            )
        assert set(people) == {"Ann.Marie", "Ann-Marie"}
        assert people["Ann.Marie"] != people["Ann-Marie"]
        assert await _room_bodies(
            session_factory, bridge.room_id, people["Ann.Marie"]
        ) == ["from the first"]
        assert await _room_bodies(
            session_factory, bridge.room_id, people["Ann-Marie"]
        ) == ["from the second"]


class TestAPlatformThatCannotKeepQuiet:
    """Every process listens to it, so every process hears each post. The
    room still gets each one once: what a post writes is numbered from it."""

    async def test_a_post_every_process_hears_is_stored_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        await _loud(session_factory, bridge)
        await _boot_two(postgres_url, session_factory, processes)
        await _eventually(lambda: len(platform.listening) == 2)

        await platform.say(user_id="U3", text="heard twice", ref="m9")
        await platform.command(user_id="U3", command="help", ref="m10")

        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(Message.event_type, Message.body).where(
                        Message.room_id == bridge.room_id,
                        Message.event_type.in_(
                            ["m.room.message", "com.switch.command"]
                        ),
                    )
                )
            ).all()
        assert sorted(event_type for event_type, _ in rows) == [
            "com.switch.command",
            "m.room.message",
        ]

    async def test_a_reply_is_still_posted_once(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        bridge: Bridge,
    ) -> None:
        await _loud(session_factory, bridge)
        await _boot_two(postgres_url, session_factory, processes)

        await say_in_room(session_factory, bridge, "relayed by the holder alone")

        assert await _posted(platform, 1) == ["relayed by the holder alone"]


async def _loud(
    session_factory: async_sessionmaker[AsyncSession], bridge: Bridge
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge.bridge_id)
            .values(type=LOUD_CHAT)
        )
        await session.commit()

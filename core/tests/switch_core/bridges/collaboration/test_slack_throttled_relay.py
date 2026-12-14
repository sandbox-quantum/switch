"""A post Slack keeps throttling is posted later, never skipped.

The whole outbound path against real PostgreSQL: the bridge's
`WorkspaceConsumer` reading a room through the transport, its
`CollaborationCore` relaying each row, and the Slack adapter posting it to a
web client that answers `ratelimited` for as long as the test says. The
adapter waits out a rate limit a few times inside the delivery and then gives
up; what the room's progress does with the row after that is the question.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.clients.actor import Actor
from switch_core.clients.workspace_consumer import (
    WorkspaceConsumer,
    WorkspaceConsumerConfig,
)
from switch_core.db.models import TENANT_ZERO_ID
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.ownership_lease_store import OwnershipLeaseStore
from switch_core.transport.postgres import PostgresTransport
from tests.ownership import Holder
from tests.switch_core.bridges.collaboration.outbound_fakes import (
    posting_without_a_database,
)
from tests.switch_core.bridges.collaboration.test_slack_send_failures import (
    _adapter,
    _rate_limited,
    _StubWebClient,
)
from tests.switch_core.transport.test_postgres_transport import (
    _FakeListener,
    _transport,
    _watched_room,
)
from tests.switch_core.transport.test_stored_progress import (
    _drained,
    _member_room,
    _say,
    _stop,
    two_processes,  # noqa: F401 (a fixture)
)


def _waits(*seconds: float) -> Iterator[float]:
    """What the adapter is told each `Retry-After` comes to, in turn: the
    waits inside one delivery first, then the one the row is held back for.
    Zero after that."""
    yield from seconds
    while True:
        yield 0.0


class _Bridge:
    """One workspace's bridge reading one room, over a transport of its own."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client_id: str,
        user_id: str,
        room_id: str,
        transport_room_id: str,
        web_client: _StubWebClient,
        waits: Iterator[float],
    ) -> None:
        adapter = _adapter(web_client)
        adapter._retry_after = lambda _error: next(waits)  # type: ignore[method-assign]
        core = object.__new__(CollaborationCore)
        core._bridge_type = "slack"  # type: ignore[attr-defined]
        core._bridge_id = "bridge-1"  # type: ignore[attr-defined]
        core._bridge_display_name = "Test workspace"  # type: ignore[attr-defined]
        core._adapter = adapter  # type: ignore[assignment]
        core._human_user_ids = set()  # type: ignore[assignment]
        core._workspace_consumer_transport_user_id = user_id  # type: ignore[assignment]
        core._find_channel = lambda **_kwargs: "C1"  # type: ignore[assignment]
        core._channel_to_room = {"C1": (room_id, transport_room_id)}  # type: ignore[assignment]
        core._room_tenant = _tenant  # type: ignore[assignment]
        core._outbound_thread_root_ref = _none  # type: ignore[assignment]
        core._outbound_groups = {}  # type: ignore[assignment]
        core._flushing_outbound_groups = []  # type: ignore[assignment]
        posting_without_a_database(core)
        self.listener = _FakeListener()
        self.transport: PostgresTransport = _transport(
            session_factory,
            client_id=client_id,
            user_id=user_id,
            listener=self.listener,
        )
        actor = Actor(
            client_id=client_id,
            tenant_id=TENANT_ZERO_ID,
            transport_user_id=user_id,
            display_name="bridge",
            session_factory=session_factory,
            client_store=ClientStore(),
            config=WorkspaceConsumerConfig(bridge_id="bridge-1"),
            transport_factory=lambda _actor: self.transport,
        )
        actor.transport = self.transport
        self.consumer = WorkspaceConsumer(actor=actor, collaboration_core=core)
        self.consumer.setup()
        self.task: asyncio.Task[None] | None = None

    async def start(self, holder: Holder) -> None:
        cursors = await holder.cursors(self.transport.client_id)
        self.task = asyncio.create_task(
            self.transport.receive_forever(
                cursors,
                row_types=WorkspaceConsumer.ROW_TYPES,
                rooms_at_once=WorkspaceConsumer.ROOMS_AT_ONCE,
            )
        )
        await _watched_room(self.transport)


async def _tenant(*_args: Any, **_kwargs: Any) -> str:
    return TENANT_ZERO_ID


async def _none(*_args: Any, **_kwargs: Any) -> None:
    return None


def _texts(web_client: _StubWebClient) -> list[str]:
    return [call["text"] for call in web_client.posted]


async def _until(condition: Any, what: str) -> None:
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never {what}")


async def test_a_post_slack_keeps_throttling_is_posted_once_slack_lets_it(
    session_factory: async_sessionmaker[AsyncSession],
    two_processes: tuple[Holder, Holder],  # noqa: F811
) -> None:
    room_id, room, client_id, user_id = await _member_room(session_factory)
    throttled = _rate_limited("1")
    web_client = _StubWebClient([throttled, throttled, throttled])
    bridge = _Bridge(
        session_factory, client_id, user_id, room_id, room, web_client, _waits()
    )
    await bridge.start(two_processes[0])

    await _say(session_factory, room, "one")
    await bridge.listener.announce(room_id)
    await _until(lambda: len(web_client.attempts) >= 3, "tried three times")
    await _say(session_factory, room, "two")
    await bridge.listener.announce(room_id)
    await _until(lambda: len(web_client.posted) >= 2, "posted both")
    await _drained(bridge.transport)

    assert _texts(web_client) == ["one", "two"]
    assert bridge.task is not None
    await _stop(bridge.transport, bridge.task, two_processes[0])


async def test_a_throttled_post_is_left_for_whoever_holds_the_bridge_next(
    session_factory: async_sessionmaker[AsyncSession],
    two_processes: tuple[Holder, Holder],  # noqa: F811
) -> None:
    room_id, room, client_id, user_id = await _member_room(session_factory)
    first, second = two_processes
    throttled = _rate_limited("1")
    before = _StubWebClient([throttled, throttled, throttled])
    # Waits inside the delivery come to nothing; the third answer holds the
    # row back for a minute, long past when this process stops.
    bridge = _Bridge(
        session_factory, client_id, user_id, room_id, room, before, _waits(0, 0, 60)
    )
    await bridge.start(first)
    await _say(session_factory, room, "one")
    await bridge.listener.announce(room_id)
    await _until(lambda: len(before.attempts) >= 3, "tried three times")
    await _drained(bridge.transport)
    assert bridge.task is not None
    await _stop(bridge.transport, bridge.task, first)
    async with session_factory() as session:
        await OwnershipLeaseStore().release_all(session, first.process_id)
        await session.commit()

    after = _StubWebClient([])
    bridge = _Bridge(
        session_factory, client_id, user_id, room_id, room, after, _waits()
    )
    await bridge.start(second)
    await _drained(bridge.transport)

    assert _texts(before) == []
    assert _texts(after) == ["one"]
    assert bridge.task is not None
    await _stop(bridge.transport, bridge.task, second)

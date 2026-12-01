"""A bridge starts with set-based reads, not one per room or per person.

A process starting a copy of a bridge, or taking one over from another,
records the bridge in each room it carries and starts an actor for each
person the bridge knows. Both used to read one row at a time, so a bridge with
hundreds of rooms and a thousand people took thousands of serial queries
before its socket connected. Against real Postgres: the statements counted
for few rooms and people and for many must be the same.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.lifecycle_service import (
    CollaborationBridgeLifecycleService,
)
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    ClientRoom,
    CollaborationBridge,
    ExternalUser,
    Room,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore
from tests.switch_core.statement_counts import StatementCounts


class _Seed:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory
        self._n = 0
        self.bridge_id = ""
        self.bridge_client_id = ""

    def _next(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-{self._n}"

    async def bridge(self) -> None:
        async with tenant_session(self._sessions, TENANT_ZERO_ID) as session:
            client = Client(
                transport_user_id="@bridge:test", display_name="bridge", type="bridge"
            )
            session.add(client)
            await session.flush()
            bridge = CollaborationBridge(
                type="slack",
                display_name="Slack",
                connection_config={},
                client_id=client.id,
                status="running",
            )
            session.add(bridge)
            await session.commit()
            self.bridge_id, self.bridge_client_id = bridge.id, client.id

    async def rooms(self, count: int, *, with_bridge: bool) -> None:
        async with tenant_session(self._sessions, TENANT_ZERO_ID) as session:
            for _ in range(count):
                name = self._next("room")
                room = Room(
                    transport_room_id=f"!{name}:test",
                    name=name,
                    description="d",
                    bridge_id=self.bridge_id,
                    external_channel_id=f"C-{name}",
                )
                session.add(room)
                await session.flush()
                if with_bridge:
                    session.add(
                        ClientRoom(client_id=self.bridge_client_id, room_id=room.id)
                    )
            await session.commit()

    async def people(self, count: int) -> None:
        async with tenant_session(self._sessions, TENANT_ZERO_ID) as session:
            for _ in range(count):
                name = self._next("person")
                client = Client(
                    transport_user_id=f"@{name}:test", display_name=name, type="human"
                )
                session.add(client)
                await session.flush()
                session.add(
                    ExternalUser(
                        bridge_id=self.bridge_id,
                        external_user_id=f"U-{name}",
                        external_username=name,
                        client_id=client.id,
                    )
                )
            await session.commit()


def _lifecycle(
    session_factory: async_sessionmaker[AsyncSession],
) -> CollaborationBridgeLifecycleService:
    service = object.__new__(CollaborationBridgeLifecycleService)
    service._session_factory = session_factory  # type: ignore[attr-defined]
    service._room_store = RoomStore()  # type: ignore[attr-defined]
    return service


class _Clients:
    """The process's running clients: none yet, so each person's is started."""

    def __init__(self) -> None:
        self.started: list[str] = []

    def get(self, client_id: str) -> None:
        return None

    def start_client(self, record: Client) -> Any:
        self.started.append(record.id)
        return SimpleNamespace(transport_user_id=record.transport_user_id)


def _core(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str
) -> tuple[CollaborationCore, _Clients]:
    core = object.__new__(CollaborationCore)
    clients = _Clients()
    core._session_factory = session_factory  # type: ignore[attr-defined]
    core._bridge_id = bridge_id  # type: ignore[attr-defined]
    core._bridge_tenant_id = TENANT_ZERO_ID  # type: ignore[attr-defined]
    core._external_user_store = ExternalUserStore()  # type: ignore[attr-defined]
    core._client_store = ClientStore()  # type: ignore[attr-defined]
    core._client_lifecycle = clients  # type: ignore[attr-defined]
    core._adapter = SimpleNamespace(prime_mention_targets=lambda targets: None)  # type: ignore[attr-defined]
    core._human_actors = {}  # type: ignore[attr-defined]
    core._human_user_ids = set()  # type: ignore[attr-defined]
    return core, clients


async def test_recording_the_bridge_in_its_rooms_does_not_grow_with_rooms(
    session_factory: async_sessionmaker[AsyncSession],
    statement_counts: StatementCounts,
) -> None:
    seed = _Seed(session_factory)
    await seed.bridge()
    lifecycle = _lifecycle(session_factory)

    async def record() -> int:
        with statement_counts.scope("record") as scope:
            await lifecycle._record_bridge_memberships(
                seed.bridge_id, TENANT_ZERO_ID, seed.bridge_client_id
            )
        return scope.count

    await seed.rooms(3, with_bridge=True)
    few = await record()
    await seed.rooms(60, with_bridge=True)
    many = await record()
    assert many == few

    # A room it is missing from is still recorded, and only that one.
    await seed.rooms(1, with_bridge=False)
    await record()
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        assert not await RoomStore().bridge_rooms_without_client(
            session, seed.bridge_id, seed.bridge_client_id
        )


async def test_starting_the_bridges_people_does_not_grow_with_people(
    session_factory: async_sessionmaker[AsyncSession],
    statement_counts: StatementCounts,
) -> None:
    seed = _Seed(session_factory)
    await seed.bridge()

    async def load() -> tuple[int, _Clients]:
        core, clients = _core(session_factory, seed.bridge_id)
        with statement_counts.scope("people") as scope:
            await core._load_existing_human_actors()
        return scope.count, clients

    await seed.people(3)
    few, _ = await load()
    await seed.people(60)
    many, clients = await load()

    assert many == few
    assert len(clients.started) == 63

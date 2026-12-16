"""`create_room` resolves the instance default bridge — now per tenant
(CHOO-2623).

`CollaborationBridgeStore.get_default` used to select `is_default` with no
tenant filter and finish in `.one_or_none()`. That was correct as long as at
most one bridge anywhere was ever marked default. The partial unique index
backing `is_default` became `unique (tenant_id) where is_default`
(`ix_collaboration_bridges_single_default`), so the moment a second tenant
nominates its own default, the same unfiltered query matches both rows and
raises `MultipleResultsFound` — a 500 out of `create_room`, for *every*
tenant, including the one that already had a working default before the
second ever onboarded.

Exercised through `RoomService.create_room` against real Postgres
(`CollaborationBridgeStore` and `RoomStore` are the production ones) rather
than by calling `get_default` directly, because "does the room a caller asked
for actually get created" is what regressed and what a fix has to restore.
Only `_matrix_admin` and the collaboration bridge's own runtime handle
(`_collab_lifecycle`) are faked — Matrix and a live bridge connection are not
this bug's concern, and each room's `bridge_id` still has to satisfy the real
composite foreign key to `collaboration_bridges (tenant_id, id)`, so a fix
that resolved the *wrong* tenant's default would fail loudly here too.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.models import CreatedChannel
from switch_core.db.models import Client, CollaborationBridge, Tenant
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_service import RoomCreateConfig, RoomService
from switch_core.tenant_context import tenant_scope

pytestmark = pytest.mark.no_ambient_tenant


class _FakeProvisioning:
    """Provisioning, which room_service calls with no session open."""

    def __init__(self) -> None:
        self._n = 0
        self.invited: list[tuple[str, str]] = []

    async def create_room(self, name: str, topic: str) -> str:
        self._n += 1
        return f"!room-{self._n}:switch.local"

    async def record_join(
        self, session: object, room_id: str, user_id: str
    ) -> Callable[[], None]:
        raise NotImplementedError

    async def invite_to_room(self, room_id: str, user_id: str) -> None:
        self.invited.append((room_id, user_id))


class _FakeAdapter:
    adds_people_by_invitation = False

    adds_creator_to_public_channel = False

    async def create_channel(
        self, name: str, topic: str, *, channel_type: str = "channel_public"
    ) -> CreatedChannel:
        return CreatedChannel(id=f"chan-{uuid.uuid4().hex[:8]}", name=name)

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        return None

    async def ensure_channel_subscriptions(
        self, channels: list[tuple[str, str]]
    ) -> None:
        return None


class _FakeCollaborationCore:
    """The running half of a bridge — `create_room` never opens a session on
    this, so it does not need to be the real `CollaborationCore`."""

    def __init__(self, transport_user_id: str) -> None:
        self._workspace_consumer_transport_user_id = transport_user_id
        self.adapter = _FakeAdapter()
        self.mappings: list[tuple[str, str, str, str]] = []

    def begin_provisioning(self, external_channel_id: str) -> None:
        return None

    def end_provisioning(self, external_channel_id: str) -> None:
        return None

    async def announce_connection(self, channel_id: str) -> None:
        return None

    def add_room_mapping(
        self,
        room_id: str,
        transport_room_id: str,
        external_channel_id: str,
        tenant_id: str,
    ) -> None:
        self.mappings.append(
            (room_id, transport_room_id, external_channel_id, tenant_id)
        )


class _FakeLifecycle:
    def __init__(self, bridges: dict[str, _FakeCollaborationCore]) -> None:
        self._bridges = bridges
        # Bridges whose rooms changed, announced for the other processes.
        self.rooms_changed_for: list[str] = []

    def get(self, bridge_id: str) -> Any:
        return self._bridges.get(bridge_id)

    def rooms_changed(self, bridge_id: str) -> None:
        self.rooms_changed_for.append(bridge_id)

    def typed_commands(self, bridge_type, connection_config):
        return {}

    def channel_creation_blocker(
        self, bridge_type: str, connection_config: object
    ) -> str | None:
        return None


class _NoRunningClients:
    """No agents, no already-running system clients — keeps the test to
    exactly the bridge-resolution path the bug is in."""

    def get_tenant_agent(self, agent_id: str, tenant_id: str) -> Any:
        return None

    def get_by_type(self, client_type: str, tenant_id: str) -> list[Any]:
        return []


async def _make_default_bridge(
    session_factory: async_sessionmaker[AsyncSession], *, tenant_id: str
) -> str:
    """A bridge client and a bridge nominated default, filed under `tenant_id`.

    Opened on its own session, inside `tenant_session(tenant_id)`, rather
    than on a session shared with the other tenant's fixture rows with
    `tenant_scope(tenant_id)` layered around just this call. `set_config`
    rides `after_begin`, so it is issued once, the first time a session's
    transaction opens — a session whose transaction had already begun under
    a different tenant (or none, here, since this suite runs under
    `no_ambient_tenant`) would keep telling the database that regardless of
    what the contextvar is rebound to afterwards. Opening a fresh session
    inside the binding is what actually moves it.
    """
    async with tenant_session(session_factory, tenant_id) as session:
        client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:switch.local",
            display_name="bridge client",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        bridge = CollaborationBridge(
            type="mattermost",
            display_name="MM",
            client_id=client.id,
            status="active",
            is_default=True,
        )
        session.add(bridge)
        await session.flush()
        await session.commit()
        return bridge.id


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    bridges: dict[str, _FakeCollaborationCore],
    provisioning: _FakeProvisioning,
) -> RoomService:
    svc = object.__new__(RoomService)
    svc._session_factory = session_factory  # type: ignore[assignment]
    svc._room_store = RoomStore()  # type: ignore[assignment]
    svc._agent_store = AgentStore()  # type: ignore[assignment]
    svc._client_lifecycle = _NoRunningClients()  # type: ignore[assignment]
    svc._collab_lifecycle = _FakeLifecycle(bridges)  # type: ignore[assignment]
    svc._collab_bridge_store = CollaborationBridgeStore()  # type: ignore[assignment]
    svc._provisioning = provisioning  # type: ignore[assignment]
    return svc


async def test_create_room_succeeds_for_each_tenants_own_default_bridge(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_a = f"tenant-{uuid.uuid4().hex[:8]}"
    tenant_b = f"tenant-{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add_all(
            [
                Tenant(id=tenant_a, slug=tenant_a, name="A"),
                Tenant(id=tenant_b, slug=tenant_b, name="B"),
            ]
        )
        await session.commit()

    bridge_a = await _make_default_bridge(session_factory, tenant_id=tenant_a)
    bridge_b = await _make_default_bridge(session_factory, tenant_id=tenant_b)

    provisioning = _FakeProvisioning()
    svc = _service(
        session_factory,
        bridges={
            bridge_a: _FakeCollaborationCore("@bot-a:switch.local"),
            bridge_b: _FakeCollaborationCore("@bot-b:switch.local"),
        },
        provisioning=provisioning,
    )

    # Before the fix this raised MultipleResultsFound out of
    # `CollaborationBridgeStore.get_default` — for tenant A too, even though
    # tenant A's own default bridge was never ambiguous on its own.
    with tenant_scope(tenant_a):
        result_a = await svc.create_room(
            RoomCreateConfig(
                name="Room A", description="d", channel_type="channel_public"
            )
        )
    with tenant_scope(tenant_b):
        result_b = await svc.create_room(
            RoomCreateConfig(
                name="Room B", description="d", channel_type="channel_public"
            )
        )

    assert result_a.room.bridge_id == bridge_a
    assert result_a.room.tenant_id == tenant_a
    assert result_b.room.bridge_id == bridge_b
    assert result_b.room.tenant_id == tenant_b

"""A channel Switch makes that someone still has to set up on the platform
before Switch can post there (a Teams private channel, which the app has to be
added to by hand) is said so: in the room, for whoever looks at it in Switch,
and to whoever made the room, beside its other post-creation notes. Against
real Postgres, with only the live bridge faked."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.models import CreatedChannel
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import Client, CollaborationBridge, Room
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_service import RoomCreateConfig, RoomService

_NOTE = "Add the Switch app to this channel before Switch can post there."


class _Provisioning:
    async def create_room(self, name: str, topic: str) -> str:
        return f"!room-{uuid.uuid4().hex[:8]}:switch.local"

    async def invite_to_room(self, room_id: str, user_id: str) -> None:
        return None


class _Adapter:
    adds_people_by_invitation = False

    adds_creator_to_public_channel = False

    def __init__(self, note: str | None) -> None:
        self.note = note

    async def create_channel(
        self, name: str, topic: str, *, channel_type: str = "channel_public"
    ) -> CreatedChannel:
        return CreatedChannel(id="chan-1", name=name, setup_note=self.note)

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        return None

    async def ensure_channel_subscriptions(
        self, channels: list[tuple[str, str]]
    ) -> None:
        return None


class _Bridge:
    def __init__(self, note: str | None) -> None:
        self._workspace_consumer_transport_user_id = "@bot:switch.local"
        self.adapter = _Adapter(note)

    def begin_provisioning(self, external_channel_id: str) -> None:
        return None

    def end_provisioning(self, external_channel_id: str) -> None:
        return None

    async def announce_connection(self, channel_id: str) -> None:
        return None

    def add_room_mapping(self, *args: Any) -> None:
        return None


class _Lifecycle:
    def __init__(self, bridges: dict[str, _Bridge]) -> None:
        self._bridges = bridges

    def get(self, bridge_id: str) -> Any:
        return self._bridges.get(bridge_id)

    def rooms_changed(self, bridge_id: str) -> None:
        return None

    def typed_commands(self, bridge_type, connection_config):  # type: ignore[no-untyped-def]
        return {}

    def channel_creation_blocker(
        self, bridge_type: str, connection_config: object
    ) -> str | None:
        return None


class _NoClients:
    def get_tenant_agent(self, agent_id: str, tenant_id: str) -> Any:
        return None

    def get_by_type(self, client_type: str, tenant_id: str) -> list[Any]:
        return []


class _Admin:
    def __init__(self) -> None:
        self.told: list[dict[str, Any]] = []

    async def send_admin(self, room_id: str, body: str, **kwargs: Any) -> str:
        self.told.append({"room_id": room_id, "body": body, **kwargs})
        return "$note"


async def _service(
    session_factory: async_sessionmaker[AsyncSession], note: str | None
) -> tuple[RoomService, str, _Admin]:
    async with session_factory() as session:
        client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:switch.local",
            display_name="bridge client",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        bridge = CollaborationBridge(
            type="teams",
            display_name="Teams",
            client_id=client.id,
            status="active",
        )
        session.add(bridge)
        await session.commit()
        bridge_id = bridge.id
    admin = _Admin()
    svc = object.__new__(RoomService)
    svc._session_factory = session_factory  # type: ignore[assignment]
    svc._room_store = RoomStore()  # type: ignore[assignment]
    svc._agent_store = AgentStore()  # type: ignore[assignment]
    svc._client_lifecycle = _NoClients()  # type: ignore[assignment]
    svc._collab_lifecycle = _Lifecycle({bridge_id: _Bridge(note)})  # type: ignore[assignment]
    svc._collab_bridge_store = CollaborationBridgeStore()  # type: ignore[assignment]
    svc._provisioning = _Provisioning()  # type: ignore[assignment]
    svc._admin = lambda tenant_id: admin  # type: ignore[assignment,method-assign,return-value]
    return svc, bridge_id, admin


async def test_a_room_whose_channel_needs_setting_up_says_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    svc, bridge_id, admin = await _service(session_factory, _NOTE)

    result = await svc.create_room(
        RoomCreateConfig(
            name="Payments",
            description="d",
            bridge_id=bridge_id,
            channel_type="channel_public",
        )
    )

    assert {
        "kind": "channel_setup",
        "id": "chan-1",
        "error": _NOTE,
    } in result.failed_attachments
    assert admin.told == [
        {
            "room_id": result.room.transport_room_id,
            "body": f"⚠️ {_NOTE}",
            "message_type": AdminMessageType.CHANNEL_SETUP,
            "thread_root_id": None,
        }
    ]


async def test_a_channel_that_is_ready_says_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    svc, bridge_id, admin = await _service(session_factory, None)

    result = await svc.create_room(
        RoomCreateConfig(
            name="Payments",
            description="d",
            bridge_id=bridge_id,
            channel_type="channel_public",
        )
    )

    assert not [f for f in result.failed_attachments if f["kind"] == "channel_setup"]
    assert admin.told == []


async def test_attaching_a_bridge_that_makes_such_a_channel_says_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    svc, bridge_id, admin = await _service(session_factory, _NOTE)
    async with session_factory() as session:
        room = await RoomStore().create(
            session,
            Room(
                transport_room_id="!unbridged:switch.local",
                name="Payments",
                description="d",
                metadata_={"created_by_kind": "user"},
            ),
        )
        await session.commit()
        room_id = room.id

    await svc.link_bridge_to_room(
        room_id,
        bridge_id,
        "channel_public",
        acting_user_id=None,
        acting_is_operator=True,
    )

    assert [t["body"] for t in admin.told] == [f"⚠️ {_NOTE}"]
    assert admin.told[0]["room_id"] == "!unbridged:switch.local"

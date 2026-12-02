"""A room's routing in its detail, `GET/PUT /rooms/{id}/routing`, the
workspace's default (`/decision-settings/default-routing`), and the older
auto-route toggle (`PUT /rooms/{id}/auto-route`), through the real routes on
Postgres.

The detail says whether auto-route is on, whether it can act (the
workspace's decision backend) and why not, and the room's triage agent; the
toggle writes the same settings `!auto-route` does. On a server with the
`decision_routing` flag off there is neither: the detail has no auto-route
and the toggle's route is not mounted, as `gateway/app.py` mounts it.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    DecisionSettings,
    Room,
    TenantMember,
    User,
    room_agents,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import AUTO_ROUTE_FALLBACK_KEY, RoomStore
from switch_core.db.stores.server_settings_store import ServerSettingsStore
from switch_core.db.stores.user_store import UserStore
from switch_core.decision.room import KILLSWITCH_REASON
from switch_core.decision.routing import (
    AUTO_ROUTE_ON_KEY,
    ROUTING_KEY,
    RoomRouting,
    RoutingMode,
)
from switch_core.decision.settings import (
    NO_BACKEND_REASON,
    WORKSPACE_OFF_REASON,
    DecisionAvailability,
    ServerDefault,
)
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.rooms import auto_route_router, get_decision_availability
from switch_core.gateway.rooms import router as rooms_router
from switch_core.gateway.routing import router as routing_router
from switch_core.keys import Keyring

KEYRING = Keyring.parse("test:" + "r" * 40, legacy_secret=None)


async def _older_releases_none(
    store: DecisionSettingsStore, session: AsyncSession, tenant_id: str
) -> DecisionSettings:
    """A workspace an older release turned auto-route off in (`none`), as
    the store reads it before the migration rewrites it: the CHECK keeps the
    value out of this schema."""
    return DecisionSettings(tenant_id=tenant_id, backend="none")


class _Protocol:
    def __init__(self) -> None:
        self.room_role_store = RoomRoleStore()
        self.agent_store = AgentStore()
        self.connections = SimpleNamespace(live_connection_ids=lambda: set())

    async def get_agent_statuses_by_ids_in_session(
        self, session: AsyncSession, room_id: str, agent_ids: list[str]
    ) -> dict[str, Any]:
        return {}


def _app(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    enabled: bool = True,
    server_url: str | None = "http://decision.test/decide",
    default_routing: RoutingMode = RoutingMode.FOLLOW_UPS,
) -> FastAPI:
    async def _session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(rooms_router, prefix="/rooms")
    if enabled:
        app.include_router(auto_route_router, prefix="/rooms")
    app.include_router(routing_router)
    protocol = _Protocol()
    app.dependency_overrides.update(
        {
            gw_deps.get_session: _session,
            gw_deps.get_session_factory: lambda: session_factory,
            gw_deps.get_user_store: UserStore,
            gw_deps.get_room_store: RoomStore,
            gw_deps.get_bridge_store: CollaborationBridgeStore,
            gw_deps.get_external_user_store: ExternalUserStore,
            gw_deps.get_protocol: lambda: protocol,
            gw_deps.get_config: lambda: SimpleNamespace(
                keyring=KEYRING, gateway_tenant_choice_enabled=False
            ),
            get_decision_availability: lambda: DecisionAvailability(
                enabled=enabled,
                server=ServerDefault(
                    endpoint_url=server_url, api_key=None, endpoint_allowed=True
                ),
                store=DecisionSettingsStore(),
                default_routing=default_routing,
            ),
        }
    )
    return app


async def _user(
    session_factory: async_sessionmaker[AsyncSession], name: str, role: str
) -> User:
    async with session_factory() as session:
        user = User(name=name, email=f"{name}@example.invalid", role="user")
        session.add(user)
        await session.flush()
        session.add(TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role=role))
        await session.commit()
        return user


async def _agent(session: AsyncSession, owner: User, name: str) -> Agent:
    client = Client(
        transport_user_id=f"@{name}-{uuid.uuid4().hex[:6]}:test",
        display_name=name,
        type="agent",
    )
    session.add(client)
    key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{uuid.uuid4().hex}",
        encrypted_key="enc",
        label=name,
        type="agent",
    )
    session.add(key)
    await session.flush()
    agent = Agent(
        name=name,
        description="d",
        agent_type="session_addressable",
        connector_type="claude_code",
        integration_profile={"connection_model": "session_addressable"},
        client_id=client.id,
        api_key_id=key.id,
        owner_id=owner.id,
    )
    session.add(agent)
    await session.flush()
    return agent


async def _room(
    session_factory: async_sessionmaker[AsyncSession],
    owner: User,
    visibility: str = "public",
) -> tuple[Room, Agent, Agent]:
    async with session_factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="ops",
            description="d",
            owner_id=owner.id,
            read_visibility=visibility,
            write_visibility=visibility,
        )
        session.add(room)
        await session.flush()
        triage = await _agent(session, owner, "triage")
        other = await _agent(session, owner, "other")
        for agent in (triage, other):
            await session.execute(
                room_agents.insert().values(room_id=room.id, agent_id=agent.id)
            )
        await session.commit()
        return room, triage, other


def _as(app: FastAPI, user: User) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={
            "switch_auth": create_jwt(
                user.id,
                user.email,
                user.role,
                KEYRING,
                TENANT_ZERO_ID,
                session_version=0,
                auth_time=datetime.now(UTC),
                session_id=secrets.token_urlsafe(16),
                identity_session=None,
            )
        },
    )


async def _metadata(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> dict[str, Any]:
    async with session_factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        return dict(room.metadata_ or {})


class TestTheRoomDetail:
    async def test_available_with_a_server_default(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            detail = (await client.get(f"/rooms/{room.id}")).json()

        assert detail["auto_route"] == {
            "on": False,
            "available": True,
            "reason": None,
            "fallback_agent": None,
            "fallback_agent_name": None,
            "assigned_agent": None,
            "assigned_agent_name": None,
        }

    async def test_absent_with_the_flag_off(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A server without auto-route shows rooms with no auto-route at all,
        so Console and the dashboard leave the section out."""
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory, enabled=False), owner) as client:
            response = await client.get(f"/rooms/{room.id}")

        assert response.status_code == 200, response.text
        assert response.json()["auto_route"] is None

    async def test_settings_kept_while_the_flag_is_off_come_back_with_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            await client.put(
                f"/rooms/{room.id}/auto-route",
                json={"on": True, "fallback_agent": triage.id},
            )
        async with _as(_app(session_factory, enabled=False), owner) as client:
            off = (await client.get(f"/rooms/{room.id}")).json()
        async with _as(_app(session_factory), owner) as client:
            back = (await client.get(f"/rooms/{room.id}")).json()

        assert off["auto_route"] is None
        assert back["auto_route"]["on"] is True
        assert back["auto_route"]["fallback_agent"] == triage.id

    async def test_unavailable_with_no_backend(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory, server_url=None), owner) as client:
            detail = (await client.get(f"/rooms/{room.id}")).json()

        assert detail["auto_route"]["available"] is False
        assert detail["auto_route"]["reason"] == NO_BACKEND_REASON
        assert "Switch Console → Settings → Message routing" in NO_BACKEND_REASON

    async def test_unavailable_when_the_workspace_chose_none(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        monkeypatch.setattr(DecisionSettingsStore, "get", _older_releases_none)
        async with _as(_app(session_factory), owner) as client:
            detail = (await client.get(f"/rooms/{room.id}")).json()

        assert detail["auto_route"]["available"] is False
        assert detail["auto_route"]["reason"] == WORKSPACE_OFF_REASON
        assert "Switch Console → Settings → Message routing" in WORKSPACE_OFF_REASON


class TestTheToggle:
    async def test_the_owner_turns_it_on_and_names_a_triage_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            put = await client.put(
                f"/rooms/{room.id}/auto-route",
                json={"on": True, "fallback_agent": triage.id},
            )
            detail = (await client.get(f"/rooms/{room.id}")).json()

        assert put.status_code == 200, put.text
        expected = {
            "on": True,
            "available": True,
            "reason": None,
            "fallback_agent": triage.id,
            "fallback_agent_name": "triage",
            "assigned_agent": None,
            "assigned_agent_name": None,
        }
        assert put.json() == expected
        assert detail["auto_route"] == expected
        metadata = await _metadata(session_factory, room.id)
        assert metadata[AUTO_ROUTE_ON_KEY] is True
        assert metadata[AUTO_ROUTE_FALLBACK_KEY] == triage.id

    async def test_leaving_a_field_out_keeps_it_and_null_clears_the_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            await client.put(
                f"/rooms/{room.id}/auto-route",
                json={"on": True, "fallback_agent": triage.id},
            )
            off = await client.put(f"/rooms/{room.id}/auto-route", json={"on": False})
            cleared = await client.put(
                f"/rooms/{room.id}/auto-route", json={"fallback_agent": None}
            )

        assert off.json()["on"] is False
        assert off.json()["fallback_agent"] == triage.id
        assert cleared.json()["fallback_agent"] is None
        assert cleared.json()["on"] is False

    async def test_there_is_no_toggle_with_the_flag_off(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory, enabled=False), owner) as client:
            put = await client.put(
                f"/rooms/{room.id}/auto-route", json={"fallback_agent": triage.id}
            )

        assert put.status_code == 404, put.text
        metadata = await _metadata(session_factory, room.id)
        assert AUTO_ROUTE_FALLBACK_KEY not in metadata
        assert AUTO_ROUTE_ON_KEY not in metadata

    async def test_on_is_refused_where_it_cannot_act(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory, server_url=None), owner) as client:
            refused = await client.put(
                f"/rooms/{room.id}/auto-route", json={"on": True}
            )

        assert refused.status_code == 409
        assert refused.json()["detail"] == NO_BACKEND_REASON
        assert AUTO_ROUTE_ON_KEY not in await _metadata(session_factory, room.id)

    async def test_the_one_agent_or_a_stranger_cannot_be_triage(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with session_factory() as session:
            await RoomStore().set_routing(
                session, room.id, RoomRouting(RoutingMode.ONE_AGENT, triage.id)
            )
            await session.commit()
        async with _as(_app(session_factory), owner) as client:
            assigned = await client.put(
                f"/rooms/{room.id}/auto-route", json={"fallback_agent": triage.id}
            )
            stranger = await client.put(
                f"/rooms/{room.id}/auto-route", json={"fallback_agent": "nobody-here"}
            )

        assert assigned.status_code == 422
        assert "this room's one agent" in assigned.json()["detail"]
        assert stranger.status_code == 422

    async def test_on_replaces_the_one_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, helper = await _room(session_factory, owner)
        async with session_factory() as session:
            await RoomStore().set_routing(
                session, room.id, RoomRouting(RoutingMode.ONE_AGENT, helper.id)
            )
            await session.commit()
        async with _as(_app(session_factory), owner) as client:
            before = (await client.get(f"/rooms/{room.id}")).json()
            put = await client.put(f"/rooms/{room.id}/auto-route", json={"on": True})
            detail = (await client.get(f"/rooms/{room.id}")).json()

        assert before["auto_route"]["assigned_agent"] == helper.id
        assert before["auto_route"]["assigned_agent_name"] == "other"
        assert put.status_code == 200, put.text
        assert detail["auto_route"]["on"] is True
        assert detail["auto_route"]["assigned_agent"] is None
        assert detail["routing"]["mode"] == "auto_route"

    async def test_only_the_triage_agent_leaves_the_mode_alone(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "mentions_only"}
            )
            put = await client.put(
                f"/rooms/{room.id}/auto-route", json={"fallback_agent": "triage"}
            )
            routing = (await client.get(f"/rooms/{room.id}/routing")).json()

        assert put.status_code == 200, put.text
        assert routing["mode"] == "mentions_only"
        assert routing["fallback_agent"] == {"id": triage.id, "name": "triage"}

    async def test_someone_who_does_not_own_the_room_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Auto-route is a room setting: its owner's and admins', even in a
        room everyone could once write to."""
        owner = await _user(session_factory, "owner", "member")
        writer = await _user(session_factory, "writer", "member")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), writer) as client:
            refused = await client.put(
                f"/rooms/{room.id}/auto-route", json={"on": True}
            )

        assert refused.status_code == 403
        assert AUTO_ROUTE_ON_KEY not in await _metadata(session_factory, room.id)

    async def test_a_read_only_viewer_of_a_private_room_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        viewer = await _user(session_factory, "viewer", "member")
        room, _, _ = await _room(session_factory, owner, visibility="private")
        async with session_factory() as session:
            # Owning an agent in the room lets the viewer read it, not write.
            theirs = await _agent(session, viewer, "theirs")
            await session.execute(
                room_agents.insert().values(room_id=room.id, agent_id=theirs.id)
            )
            await session.commit()
        async with _as(_app(session_factory), viewer) as client:
            detail = await client.get(f"/rooms/{room.id}")
            refused = await client.put(
                f"/rooms/{room.id}/auto-route", json={"on": True}
            )

        assert detail.status_code == 200
        assert detail.json()["can_write"] is False
        assert refused.status_code == 403
        assert AUTO_ROUTE_ON_KEY not in await _metadata(session_factory, room.id)

    async def test_a_writer_cannot_name_the_triage_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        writer = await _user(session_factory, "writer", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), writer) as client:
            named = await client.put(
                f"/rooms/{room.id}/auto-route",
                json={"on": True, "fallback_agent": triage.id},
            )
            cleared = await client.put(
                f"/rooms/{room.id}/auto-route", json={"fallback_agent": None}
            )

        assert named.status_code == 403
        assert "a room admin or a workspace admin" in named.json()["detail"]
        assert cleared.status_code == 403
        metadata = await _metadata(session_factory, room.id)
        assert AUTO_ROUTE_FALLBACK_KEY not in metadata
        assert AUTO_ROUTE_ON_KEY not in metadata

    async def test_a_workspace_admin_may_name_the_triage_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        admin = await _user(session_factory, "admin", "admin")
        room, triage, _ = await _room(session_factory, owner, visibility="private")
        async with _as(_app(session_factory), admin) as client:
            put = await client.put(
                f"/rooms/{room.id}/auto-route",
                json={"on": True, "fallback_agent": triage.id},
            )

        assert put.status_code == 200
        assert put.json()["on"] is True
        assert put.json()["fallback_agent"] == triage.id


class TestTheRoutingRoutes:
    async def test_the_detail_and_the_route_show_the_default(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            detail = (await client.get(f"/rooms/{room.id}")).json()
            routing = await client.get(f"/rooms/{room.id}/routing")

        expected = {
            "mode": "follow_ups",
            "agent": None,
            "source": "server_default",
            "fallback_agent": None,
            "default_mode": "follow_ups",
            "default_source": "server_default",
            "available": True,
            "reason": None,
        }
        assert detail["routing"] == expected
        assert routing.status_code == 200
        assert routing.json() == expected

    async def test_each_mode_then_default(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, triage, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            auto = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "auto_route"}
            )
            mentions = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "mentions_only"}
            )
            one = await client.put(
                f"/rooms/{room.id}/routing",
                json={"mode": "one_agent", "agent": "triage"},
            )
            one_metadata = await _metadata(session_factory, room.id)
            back = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "default"}
            )
            detail = (await client.get(f"/rooms/{room.id}")).json()

        assert auto.status_code == 200, auto.text
        assert auto.json()["mode"] == "auto_route"
        assert auto.json()["source"] == "own"
        assert mentions.json()["mode"] == "mentions_only"
        assert one.json()["mode"] == "one_agent"
        assert one.json()["agent"] == {"id": triage.id, "name": "triage"}
        assert one_metadata[ROUTING_KEY] == {"mode": "one_agent", "agent_id": triage.id}
        assert back.json()["mode"] == "follow_ups"
        assert back.json()["source"] == "server_default"
        assert ROUTING_KEY not in await _metadata(session_factory, room.id)
        assert detail["routing"] == back.json()
        assert detail["auto_route"]["on"] is False

    async def test_the_workspace_default_reaches_a_room_that_never_chose(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        admin = await _user(session_factory, "admin", "admin")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), admin) as client:
            before = (await client.get("/decision-settings/default-routing")).json()
            put = await client.put(
                "/decision-settings/default-routing", json={"mode": "mentions_only"}
            )
            routing = (await client.get(f"/rooms/{room.id}/routing")).json()
            cleared = await client.put(
                "/decision-settings/default-routing", json={"mode": None}
            )

        assert before == {"mode": None, "server_default": "follow_ups"}
        assert put.status_code == 200, put.text
        assert put.json() == {"mode": "mentions_only", "server_default": "follow_ups"}
        assert routing["mode"] == "mentions_only"
        assert routing["source"] == "workspace_default"
        assert routing["default_mode"] == "mentions_only"
        assert routing["default_source"] == "workspace_default"
        assert cleared.json() == {"mode": None, "server_default": "follow_ups"}

    async def test_auto_route_where_it_cannot_act_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        admin = await _user(session_factory, "admin", "admin")
        room, _, _ = await _room(session_factory, owner)
        app = _app(session_factory, server_url=None)
        async with _as(app, owner) as client:
            refused = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "auto_route"}
            )
            routing = (await client.get(f"/rooms/{room.id}/routing")).json()
        async with _as(app, admin) as client:
            default = await client.put(
                "/decision-settings/default-routing", json={"mode": "auto_route"}
            )

        assert refused.status_code == 409
        assert refused.json()["detail"] == {
            "code": "auto_route_unavailable",
            "message": NO_BACKEND_REASON,
        }
        assert routing["available"] is False
        assert routing["reason"] == NO_BACKEND_REASON
        assert default.status_code == 409
        assert default.json()["detail"]["code"] == "auto_route_unavailable"

    async def test_an_auto_route_room_that_cannot_act_says_so(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        app = _app(
            session_factory, server_url=None, default_routing=RoutingMode.AUTO_ROUTE
        )
        async with _as(app, owner) as client:
            routing = (await client.get(f"/rooms/{room.id}/routing")).json()

        assert routing["mode"] == "auto_route"
        assert routing["available"] is False

    async def test_the_operator_s_kill_switch_shows_in_the_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        app = _app(session_factory, default_routing=RoutingMode.AUTO_ROUTE)
        async with session_factory() as session:
            await ServerSettingsStore().set_auto_route(
                session, disabled=True, reason="provider outage"
            )
            await session.commit()
        async with _as(app, owner) as client:
            routing = (await client.get(f"/rooms/{room.id}/routing")).json()
            # Choosing Auto-route is still allowed: the setting waits for the
            # switch to come back on.
            put = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "auto_route"}
            )

        assert routing["mode"] == "auto_route"
        assert routing["available"] is False
        assert routing["reason"] == f"{KILLSWITCH_REASON} Their reason: provider outage"
        assert put.status_code == 200
        assert put.json()["source"] == "own"

    async def test_the_one_agent_is_checked(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), owner) as client:
            missing = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "one_agent"}
            )
            extra = await client.put(
                f"/rooms/{room.id}/routing",
                json={"mode": "follow_ups", "agent": "triage"},
            )
            stranger = await client.put(
                f"/rooms/{room.id}/routing",
                json={"mode": "one_agent", "agent": "nobody-here"},
            )
            unknown = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "sometimes"}
            )

        assert missing.status_code == 422
        assert missing.json()["detail"]["code"] == "agent_required"
        assert extra.status_code == 422
        assert extra.json()["detail"]["code"] == "agent_not_for_mode"
        assert stranger.status_code == 422
        assert stranger.json()["detail"]["code"] == "agent_not_in_room"
        assert unknown.status_code == 422
        assert ROUTING_KEY not in await _metadata(session_factory, room.id)

    async def test_only_the_room_s_owner_and_admins_change_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        writer = await _user(session_factory, "writer", "member")
        admin = await _user(session_factory, "admin", "admin")
        room, _, _ = await _room(session_factory, owner)
        async with _as(_app(session_factory), writer) as client:
            seen = await client.get(f"/rooms/{room.id}/routing")
            refused = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "mentions_only"}
            )
            default = await client.put(
                "/decision-settings/default-routing", json={"mode": "mentions_only"}
            )
            default_seen = await client.get("/decision-settings/default-routing")
        async with _as(_app(session_factory), admin) as client:
            allowed = await client.put(
                f"/rooms/{room.id}/routing", json={"mode": "mentions_only"}
            )

        assert seen.status_code == 200
        assert refused.status_code == 403
        assert default.status_code == 403
        assert default_seen.status_code == 403
        assert allowed.status_code == 200

    async def test_a_private_room_is_not_found_for_someone_who_cannot_see_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _user(session_factory, "owner", "member")
        stranger = await _user(session_factory, "stranger", "member")
        room, _, _ = await _room(session_factory, owner, visibility="private")
        async with _as(_app(session_factory), stranger) as client:
            seen = await client.get(f"/rooms/{room.id}/routing")

        assert seen.status_code == 404

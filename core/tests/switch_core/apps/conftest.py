"""A workspace with the design playground's app installed from the server's
configuration, as `main` keeps it: the design store declared as a plugin,
the playground's manifest (`playground/app.json`) declared as an app, real
chat, room and template services on real Postgres, and the gateway's app
routes behind a header that says who is asking.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.apps.manifest import AppError, AppManifest
from switch_core.apps.service import Apps
from switch_core.apps.urls import installed_app_urls
from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.resource.service import ResourceService
from switch_core.chats.service import ChatError, ChatService
from switch_core.config import SwitchConfig
from switch_core.db.models import Agent, Client, User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.document_store import DocumentStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.reference_type_store import ReferenceTypeStore
from switch_core.db.stores.room_group_store import RoomGroupStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.decision.settings import DecisionAvailability
from switch_core.gateway.apps import app_error_response
from switch_core.gateway.apps import router as apps_router
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.chats import chat_error_response
from switch_core.gateway.chats import router as chats_router
from switch_core.gateway.dependencies import (
    get_config,
    get_protocol,
    get_room_yaml_service,
    get_session,
)
from switch_core.plugins.declared import DeclaredPlugin
from switch_core.plugins.items import RoomItems
from switch_core.room_service import RoomService
from switch_core.transport.observer import IgnoreParticipantMessages
from tests.conftest import TEST_KEYRING
from tests.routing import router_on
from tests.switch_core.bridges.agent.operations.conftest import (
    FakeLifecycle,
    RecordingSystemActor,
)
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.conftest import (
    _chat_service,
    _FakeActivityListener,
    _FakeLifecycle,
    _FakeListener,
    _user,
)

TENANT = "00000000-0000-0000-0000-000000000000"
MANIFEST_PATH = Path(__file__).resolve().parents[4] / "playground" / "app.json"
SECRET_ENV = "SWITCH_PLUGIN_SECRET_DESIGN_STORE"


def playground_manifest() -> dict[str, Any]:
    return dict(json.loads(MANIFEST_PATH.read_text()))


def design_store() -> DeclaredPlugin:
    return DeclaredPlugin.model_validate(
        {
            "slug": "design-store",
            "name": "Design store",
            "baseUrl": "http://127.0.0.1:8300",
            "itemTypes": [
                {
                    "name": "design",
                    "instructions": "A design: a web page shown beside the chat.",
                    "accesses": ["read", "write"],
                }
            ],
            "secretEnv": SECRET_ENV,
        }
    )


def config() -> SwitchConfig:
    return SwitchConfig(
        db_host="h",
        db_port="5432",
        db_user="u",
        db_password="p",
        db_name="d",
        id_server_name="switch.test",
        agent_registration_token="t",
        secret_keys="test:" + "x" * 40,
        gateway_admin_email="a@b.c",
        gateway_admin_password="pw",
    )


@dataclass
class World:
    factory: async_sessionmaker[AsyncSession]
    chats: ChatService
    room_service: RoomService
    items: RoomItems
    apps: Apps
    protocol: Any
    client: httpx.AsyncClient
    # What the platform posted as a kickoff: an agent's brief.
    kickoffs: RecordingSystemActor
    alice: User
    bob: User
    admin: User
    # Alice's: the playground's designer, which takes requests from her alone.
    designer: Agent
    # Alice's: an agent that runs actions for her.
    buddy: Agent

    def as_user(self, user: User) -> dict[str, str]:
        return {"x-user": user.id}

    async def run(self, user: User, params: dict[str, Any]) -> httpx.Response:
        return await self.client.post(
            "/apps/playground/actions/new-design",
            json={"params": params},
            headers=self.as_user(user),
        )


async def _agent(
    factory: async_sessionmaker[AsyncSession],
    lifecycle: _FakeLifecycle,
    name: str,
    owner: User,
    policy: dict[str, Any] | None,
) -> Agent:
    async with factory() as session:
        agent = await add_agent(session, name=name, owner_id=owner.id)
        agent.addressing_policy = policy
        client = await session.get(Client, agent.client_id)
        assert client is not None
        lifecycle.agents[agent.id] = SimpleNamespace(
            client_id=client.id, transport_user_id=client.transport_user_id
        )
        await session.commit()
        return agent


@pytest.fixture
async def world(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[World]:
    monkeypatch.setenv(SECRET_ENV, "design-store-secret-" + "x" * 24)
    settings = config()
    async with session_factory() as session:
        alice = await _user(session, "alice", "member")
        bob = await _user(session, "bob", "member")
        admin = await _user(session, "admin", "admin")
        session.add(
            Client(
                type="admin",
                transport_user_id="@switch-admin:switch.test",
                display_name="admin",
            )
        )
        await session.commit()

    lifecycle = _FakeLifecycle()
    chats, room_service = _chat_service(
        session_factory,
        lifecycle=lifecycle,
        listener=_FakeListener(),
        activity=_FakeActivityListener(),
        connections=AgentConnectionRegistry(),
        message_observer=IgnoreParticipantMessages(),
        telemetry=None,
    )
    designer = await _agent(
        session_factory,
        lifecycle,
        "designer",
        alice,
        owner_only_policy([]).model_dump(),
    )
    buddy = await _agent(session_factory, lifecycle, "buddy", alice, None)

    items = RoomItems(
        session_factory=session_factory,
        router=router_on(session_factory),
        keyring=TEST_KEYRING,
        declared=[design_store()],
    )
    await items.declare_in(TENANT)
    apps = Apps(
        session_factory=session_factory,
        declared=[AppManifest.model_validate(playground_manifest())],
        urls=installed_app_urls(session_factory),
    )
    await apps.declare_in(TENANT)

    kickoffs = RecordingSystemActor()
    protocol = SimpleNamespace(
        session_factory=session_factory,
        agent_store=AgentStore(),
        user_store=UserStore(),
        room_store=RoomStore(),
        room_service=room_service,
        resource_service=ResourceService(
            reference_store=ReferenceStore(),
            reference_type_store=ReferenceTypeStore(),
            document_store=DocumentStore(),
            package_store=PackageStore(),
            room_link_store=RoomLinkStore(),
            session_factory=session_factory,
        ),
        bridge_store=CollaborationBridgeStore(),
        external_user_store=ExternalUserStore(),
        room_group_store=RoomGroupStore(),
        room_role_store=RoomRoleStore(),
        client_lifecycle=FakeLifecycle(kickoffs),
        connections={},
        telemetry=None,
        config=settings,
        service_broker=None,
        apps=apps,
        room_items=items,
        decisions=DecisionAvailability.from_config(settings),
        _member_adder=chats.admit_member,
        _member_join_check=chats.require_can_join,
        _member_poster=chats.post_as,
    )
    protocol.run_service = partial(AgentCore.run_service, protocol)
    protocol.room_yaml_service = partial(AgentCore.room_yaml_service, protocol)

    app = FastAPI()
    app.state.apps = apps
    app.state.chat_service = chats
    app.add_exception_handler(AppError, app_error_response)
    app.add_exception_handler(ChatError, chat_error_response)
    app.include_router(apps_router, prefix="/apps")
    app.include_router(chats_router, prefix="/chats")

    async def user_from_header(request: Request) -> User:
        async with session_factory() as session:
            user = await session.get(User, request.headers["x-user"])
            assert user is not None
            return user

    async def is_admin(request: Request) -> bool:
        return request.headers["x-user"] == admin.id

    async def session_dep() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_current_user] = user_from_header
    app.dependency_overrides[get_tenant_is_admin] = is_admin
    app.dependency_overrides[get_session] = session_dep
    app.dependency_overrides[get_config] = lambda: settings
    app.dependency_overrides[get_protocol] = lambda: protocol
    app.dependency_overrides[get_room_yaml_service] = protocol.room_yaml_service

    previous = op_context._protocol
    op_context.init_operations_protocol(protocol)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://switch.test"
        ) as client:
            yield World(
                factory=session_factory,
                chats=chats,
                room_service=room_service,
                items=items,
                apps=apps,
                protocol=protocol,
                client=client,
                kickoffs=kickoffs,
                alice=alice,
                bob=bob,
                admin=admin,
                designer=designer,
                buddy=buddy,
            )
    finally:
        op_context._protocol = previous

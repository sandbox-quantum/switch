"""An admin's agent reaches someone else's private things no further than its
owner does: administering the workspace shows neither of them a private room
they are not in, nor how someone else's agent is set up on its owner's
machine. It still sees the device an agent runs on, as its owner does.

Through the agent tools' own methods, against real Postgres.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.controller_presence import Binding
from switch_core.db.models import TENANT_ZERO_ID, Agent, Room, TenantMember
from switch_core.db.stores.agent_session_store import AgentSessionStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_invites import InviteRefused
from tests.switch_core.bridges.agent.protocol.test_room_roster_authz import (
    _make_user,
    _register,
    _service,
)

SETUP = {"known_agent_type": "claude-code", "known_agent_options": {"repo_dir": "/x"}}


async def _private_room(
    session_factory: async_sessionmaker[AsyncSession], owner_id: str, agent_id: str
) -> str:
    async with session_factory() as session:
        room = Room(
            transport_room_id="!theirs:test",
            name="theirs",
            description="",
            owner_id=owner_id,
            read_visibility="private",
            write_visibility="private",
        )
        session.add(room)
        await session.flush()
        await RoomStore().add_agents(session, room.id, [agent_id])
        await session.commit()
        return room.id


async def _set_up(
    session_factory: async_sessionmaker[AsyncSession], agent_id: str
) -> None:
    async with session_factory() as session:
        agent = await session.get(Agent, agent_id)
        assert agent is not None
        agent.metadata_ = SETUP
        await session.commit()


@pytest.fixture
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[AgentCore, str, str, str, str]:
    """The service, the owner's agent and private room, and a workspace
    admin's two agents."""
    svc = _service(session_factory)
    svc.connections = AgentConnectionRegistry()  # type: ignore[attr-defined]
    svc.agent_session_store = AgentSessionStore()  # type: ignore[attr-defined]
    svc.room_role_store = RoomRoleStore()  # type: ignore[attr-defined]
    owner = await _make_user(session_factory, "owner")
    admin = await _make_user(session_factory, "admin")
    async with session_factory() as session:
        session.add(
            TenantMember(tenant_id=TENANT_ZERO_ID, user_id=owner, role="member")
        )
        session.add(TenantMember(tenant_id=TENANT_ZERO_ID, user_id=admin, role="admin"))
        await session.commit()
    owners_agent = await _register(svc, "owners-agent", owner)
    await _set_up(session_factory, owners_agent)
    room = await _private_room(session_factory, owner, owners_agent)
    admins_agent = await _register(svc, "admins-agent", admin)
    admins_other = await _register(svc, "admins-other", admin)
    return svc, owners_agent, room, admins_agent, admins_other


async def test_an_admins_agent_does_not_see_the_room(
    world: tuple[AgentCore, str, str, str, str],
) -> None:
    svc, _owners_agent, room, admins_agent, _other = world
    rooms, _cursor = await svc.list_all_rooms(
        admins_agent, include_archived=True, name_contains=None, limit=100, cursor=None
    )
    assert room not in {r.id for r in rooms}


async def test_an_admins_agent_cannot_bring_anyone_into_the_room(
    world: tuple[AgentCore, str, str, str, str],
) -> None:
    svc, _owners_agent, room, admins_agent, _other = world
    with pytest.raises(InviteRefused):
        await svc.invite_agent_to_room(admins_agent, room, "admins-other")
    with pytest.raises(PermissionError):
        await svc.add_users_to_room(admins_agent, room, ["someone"])


async def test_an_admins_agent_sees_the_device_but_not_the_setup(
    world: tuple[AgentCore, str, str, str, str],
) -> None:
    svc, owners_agent, _room, admins_agent, _other = world
    controllers = svc.connections.controllers
    controllers.bind(
        Binding(
            agent_id=owners_agent,
            controller_id="owners-laptop",
            tenant_id=TENANT_ZERO_ID,
            controller_name="the owner's laptop",
            running=True,
        )
    )
    controllers.attach_stream(
        controllers.open(
            controller_id="owners-laptop", tenant_id=TENANT_ZERO_ID, resume_cursors={}
        )
    )

    detail = await svc.get_agent_detail(admins_agent, owners_agent)

    assert (detail.known_agent_options, detail.oauth_client_id) == (None, None)
    assert [s.controller_id for s in detail.sessions] == ["owners-laptop"]

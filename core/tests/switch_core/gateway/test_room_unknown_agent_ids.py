"""An agent id the caller's workspace has no agent for is a 404, on the route
that creates a room and on the one that adds agents to a room.

The lookup behind both routes leaves out an id it finds no agent for, and the
room service was then handed the ids as sent, so an unknown one was only
refused by the foreign key from `room_agents` to `agents`: an unhandled error
and a 500. The route coroutines are called directly against real Postgres;
the room service stands in for what happens once the ids are accepted.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Room, User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.gateway.rooms import create_room, post_room_agents
from switch_core.gateway.schemas import RoomAgentsRequest, RoomCreateRequest
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user


class _Reached(Exception):
    """Raised by the stand-in room service: the route accepted the ids."""


class _RoomService:
    async def create_room(self, *_a: Any, **_kw: Any) -> Any:
        raise _Reached

    async def add_agents_to_room(self, *_a: Any, **_kw: Any) -> Any:
        raise _Reached


async def _create(session: AsyncSession, user: User, agent_ids: list[str]) -> None:
    await create_room(
        req=RoomCreateRequest(name="plans", description="d", agent_ids=agent_ids),
        session=session,
        room_service=_RoomService(),  # type: ignore[arg-type]
        room_store=RoomStore(),
        bridge_store=None,  # type: ignore[arg-type]
        external_user_store=ExternalUserStore(),
        protocol=None,  # type: ignore[arg-type]
        decisions=None,  # type: ignore[arg-type]
        user=user,
        is_admin=False,
        agent_store=AgentStore(),
    )


async def _add(
    session: AsyncSession, user: User, room_id: str, agent_ids: list[str]
) -> None:
    await post_room_agents(
        room_id,
        RoomAgentsRequest(agent_ids=agent_ids),
        session=session,
        room_service=_RoomService(),  # type: ignore[arg-type]
        room_store=RoomStore(),
        bridge_store=None,  # type: ignore[arg-type]
        external_user_store=ExternalUserStore(),
        agent_store=AgentStore(),
        protocol=None,  # type: ignore[arg-type]
        decisions=None,  # type: ignore[arg-type]
        user=user,
        is_admin=False,
    )


async def _world(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[User, str, str]:
    """Olivia, her agent, and a room she owns."""
    async with session_factory() as session:
        olivia = await add_user(session, name="olivia")
        agent = await add_agent(session, name="olivia-agent", owner_id=olivia.id)
        room = Room(
            transport_room_id="!plans:test",
            name="plans",
            description="",
            owner_id=olivia.id,
            read_visibility="public",
            write_visibility="public",
        )
        session.add(room)
        await session.commit()
        return olivia, agent.id, room.id


class TestCreatingARoom:
    async def test_an_agent_id_nobody_has_is_a_404_naming_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        olivia, agent_id, _room_id = await _world(session_factory)
        unknown = str(uuid4())
        async with session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await _create(session, olivia, [agent_id, unknown])
        assert refused.value.status_code == 404
        assert refused.value.detail == f"Agent not found: {unknown}"

    async def test_agents_that_exist_go_on_to_the_room_service(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        olivia, agent_id, _room_id = await _world(session_factory)
        async with session_factory() as session:
            with pytest.raises(_Reached):
                await _create(session, olivia, [agent_id])


class TestAddingAgentsToARoom:
    async def test_an_agent_id_nobody_has_is_a_404_naming_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        olivia, agent_id, room_id = await _world(session_factory)
        unknown = str(uuid4())
        async with session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await _add(session, olivia, room_id, [unknown, agent_id])
        assert refused.value.status_code == 404
        assert refused.value.detail == f"Agent not found: {unknown}"

    async def test_agents_that_exist_go_on_to_the_room_service(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        olivia, agent_id, room_id = await _world(session_factory)
        async with session_factory() as session:
            with pytest.raises(_Reached):
                await _add(session, olivia, room_id, [agent_id])

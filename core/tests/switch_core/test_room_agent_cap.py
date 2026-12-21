"""One cap on the agents a room holds (`ROOM_AGENTS_MAX`), whichever way they
are put in: a room document, the gateway, an agent's tools, or Console. Every
path adds through `RoomService`, which holds it; the gateway and the agent's
create-room tool also refuse an oversize list before looking anything up."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import room_service as room_service_module
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.db.models import Room
from switch_core.db.stores.room_store import RoomStore
from switch_core.gateway.rooms import post_room_agents
from switch_core.gateway.schemas import RoomAgentsRequest
from switch_core.room_service import (
    ROOM_AGENTS_MAX,
    RoomAgentsFull,
    RoomCreateConfig,
    RoomService,
    require_room_agents_fit,
)
from switch_core.rooms_yaml import RoomSpec
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

SessionFactory = async_sessionmaker[AsyncSession]


class _Listeners:
    def invalidate(self, *_: Any) -> None:
        return None

    def invalidate_agent(self, *_: Any) -> None:
        return None


def _room_service(session_factory: SessionFactory) -> RoomService:
    unused: Any = object()
    return RoomService(
        provisioning=unused,
        room_store=RoomStore(),
        agent_store=unused,
        client_lifecycle=unused,
        collab_lifecycle=unused,
        collab_bridge_store=unused,
        resource_service=unused,
        session_factory=session_factory,
        room_cache=_Listeners(),  # type: ignore[arg-type]
    )


@pytest.fixture
def cap_of_two(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(room_service_module, "ROOM_AGENTS_MAX", 2)


async def _room_with(session_factory: SessionFactory, agents: int) -> tuple[str, str]:
    """A room holding `agents` agents, written straight to the tables, and
    one more agent outside it."""
    async with session_factory() as session:
        owner = await add_user(session, name="owner")
        room = Room(
            transport_room_id="!full:test",
            name="full",
            description="",
            owner_id=owner.id,
            read_visibility="public",
            write_visibility="public",
        )
        session.add(room)
        await session.flush()
        inside = [
            (await add_agent(session, name=f"in-{n}", owner_id=owner.id)).id
            for n in range(agents)
        ]
        await RoomStore().add_agents(session, room.id, inside)
        outside = await add_agent(session, name="outside", owner_id=owner.id)
        await session.commit()
        return room.id, outside.id


async def _agents_in(session_factory: SessionFactory, room_id: str) -> int:
    async with session_factory() as session:
        return len(await RoomStore().get_agent_ids(session, room_id))


def test_a_room_takes_agents_up_to_the_cap_and_no_further() -> None:
    require_room_agents_fit(0, ROOM_AGENTS_MAX)
    require_room_agents_fit(ROOM_AGENTS_MAX - 1, 1)
    with pytest.raises(RoomAgentsFull, match=f"at most {ROOM_AGENTS_MAX} agents"):
        require_room_agents_fit(ROOM_AGENTS_MAX - 1, 2)


def test_a_room_already_past_the_cap_keeps_its_agents() -> None:
    require_room_agents_fit(ROOM_AGENTS_MAX + 5, 0)
    with pytest.raises(RoomAgentsFull, match=f"has {ROOM_AGENTS_MAX + 5}"):
        require_room_agents_fit(ROOM_AGENTS_MAX + 5, 1)


def test_a_room_document_naming_too_many_agents_is_refused() -> None:
    with pytest.raises(ValidationError):
        RoomSpec(
            name="crowded",
            description="",
            agents=[f"agent-{n}" for n in range(ROOM_AGENTS_MAX + 1)],
        )


@pytest.mark.usefixtures("cap_of_two")
async def test_adding_past_the_cap_is_refused_and_adds_nobody(
    session_factory: SessionFactory,
) -> None:
    room_id, outside = await _room_with(session_factory, 2)

    with pytest.raises(RoomAgentsFull, match="has 2, and adding 1 would make 3"):
        await _room_service(session_factory).add_agents_to_room(
            room_id, agent_ids=[outside]
        )

    assert await _agents_in(session_factory, room_id) == 2


@pytest.mark.usefixtures("cap_of_two")
async def test_a_room_past_the_cap_keeps_working_but_cannot_grow(
    session_factory: SessionFactory,
) -> None:
    room_id, outside = await _room_with(session_factory, 3)
    service = _room_service(session_factory)
    async with session_factory() as session:
        present = await RoomStore().get_agent_ids(session, room_id)

    assert await service.add_agents_to_room(room_id, agent_ids=present[:1]) == 0
    with pytest.raises(RoomAgentsFull):
        await service.add_agents_to_room(room_id, agent_ids=[outside])
    assert await _agents_in(session_factory, room_id) == 3


@pytest.mark.usefixtures("cap_of_two")
async def test_creating_a_room_with_too_many_agents_is_refused_before_anything_exists(
    session_factory: SessionFactory,
) -> None:
    room_id, outside = await _room_with(session_factory, 2)
    async with session_factory() as session:
        present = await RoomStore().get_agent_ids(session, room_id)
        rooms_before = await session.scalar(select(func.count()).select_from(Room))

    with pytest.raises(RoomAgentsFull, match="has 0, and adding 3"):
        await _room_service(session_factory).create_room(
            RoomCreateConfig(
                name="crowded", description="", agent_ids=[*present, outside]
            )
        )

    async with session_factory() as session:
        rooms_after = await session.scalar(select(func.count()).select_from(Room))
    assert rooms_after == rooms_before


@pytest.mark.usefixtures("cap_of_two")
async def test_the_gateway_refuses_an_oversize_list_before_looking_anyone_up(
    session_factory: SessionFactory,
) -> None:
    room_id, _ = await _room_with(session_factory, 0)
    async with session_factory() as session:
        owner = await add_user(session, name="caller")
        await session.commit()
        with pytest.raises(HTTPException) as refused:
            await post_room_agents(
                room_id,
                RoomAgentsRequest(agent_ids=["a", "b", "c", "a"]),
                session,
                None,  # type: ignore[arg-type]
                RoomStore(),
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                owner,
                True,
            )

    assert refused.value.status_code == 400
    assert "adding 3 would make 3" in str(refused.value.detail)


@pytest.mark.usefixtures("cap_of_two")
async def test_an_agents_create_room_tool_refuses_too_many_agents_first() -> None:
    core = object.__new__(AgentCore)

    with pytest.raises(RoomAgentsFull, match="adding 3"):
        await core.create_moderation_room(
            "agent-1",
            name="crowded",
            description="",
            agent_names=["a", "b", "c"],
            user_names=None,
            channel_type=None,
            bridge_id=None,
            include_owner=False,
            room_kind=None,
        )

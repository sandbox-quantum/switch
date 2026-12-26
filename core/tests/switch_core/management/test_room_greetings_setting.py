"""An agent turns a room's join greetings off or on with `update_room`, with
the rights any other room setting takes: its owner owns the room. Through the
real agent operation route, against Postgres."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.clients.room_meta import AGENT_GREETINGS_KEY
from switch_core.db.models import Agent, Room, User, room_agents
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    bearer,
    build_harness,
)
from tests.switch_core.management.test_agent_operations import _agent_with_key, _call


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


async def _room_with(harness: Harness, owner: User, agent_id: str) -> str:
    async with harness.session_factory() as session:
        room = Room(
            transport_room_id="!greetings:test",
            name="greetings",
            description="",
            owner_id=owner.id,
            read_visibility="private",
            write_visibility="private",
        )
        session.add(room)
        await session.flush()
        await session.execute(
            insert(room_agents).values(room_id=room.id, agent_id=agent_id)
        )
        await session.commit()
        return room.id


async def _owner_only(harness: Harness, agent_id: str) -> None:
    """An agent that takes requests from its owner alone, so it acts with
    its owner's rights over rooms."""
    async with harness.session_factory() as session:
        await session.execute(
            update(Agent)
            .where(Agent.id == agent_id)
            .values(addressing_policy=addressing_policy_for("owner_only"))
        )
        await session.commit()


async def _metadata(harness: Harness, room_id: str) -> dict:
    async with harness.session_factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        return dict(room.metadata_ or {})


async def test_an_agent_turns_its_rooms_greetings_off_and_on(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    agent_id, key = await _agent_with_key(
        harness, owner, "helper", can_manage_agents=False
    )
    await _owner_only(harness, agent_id)
    room_id = await _room_with(harness, owner, agent_id)

    off = await _call(
        client,
        agent_id,
        "update_room",
        bearer(key),
        {"room_id": room_id, "agent_greetings": False},
    )
    assert off.status_code == 200, off.text
    assert off.json()["result"]["agent_greetings"] is False
    assert (await _metadata(harness, room_id))[AGENT_GREETINGS_KEY] is False

    on = await _call(
        client,
        agent_id,
        "update_room",
        bearer(key),
        {"room_id": room_id, "agent_greetings": True},
    )
    assert on.status_code == 200, on.text
    assert on.json()["result"]["agent_greetings"] is True
    # On is the key's absence, as for a room made with greetings on.
    assert AGENT_GREETINGS_KEY not in await _metadata(harness, room_id)


async def test_an_agent_whose_owner_does_not_own_the_room_is_refused(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    other = await add_member(harness.session_factory, "bea")
    agent_id, key = await _agent_with_key(
        harness, other, "visitor", can_manage_agents=False
    )
    await _owner_only(harness, agent_id)
    room_id = await _room_with(harness, owner, agent_id)

    refused = await _call(
        client,
        agent_id,
        "update_room",
        bearer(key),
        {"room_id": room_id, "agent_greetings": False},
    )

    assert refused.status_code == 403, refused.text
    assert AGENT_GREETINGS_KEY not in await _metadata(harness, room_id)

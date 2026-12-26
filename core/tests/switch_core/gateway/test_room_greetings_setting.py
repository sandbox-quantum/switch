"""A room's join greetings turned off or on in its settings (`PATCH
/rooms/{id}`), with the rights any other room setting takes. Through the
gateway, against Postgres."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.room_meta import AGENT_GREETINGS_KEY
from switch_core.db.models import Room
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.role_matrix.harness import (
    TENANT,
    Persona,
    build_gateway,
    client,
    seed_people,
)
from tests.switch_core.gateway.role_matrix.world import World

G = "/gateway"


async def _metadata(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> dict:
    with tenant_scope(TENANT):
        async with session_factory() as session:
            room = await session.get(Room, room_id)
            assert room is not None
            return dict(room.metadata_ or {})


async def test_the_rooms_owner_turns_greetings_off_and_on_and_nobody_else_may(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    gateway = build_gateway(session_factory)
    people = await seed_people(session_factory)
    async with client(gateway) as http:
        world = World(session_factory, people, Persona.OWNER.value, http, gateway)
        # Everyone may read it; only its owner and admins may change it.
        room_id = await world.readable_room()
        path = f"{G}/rooms/{room_id}"

        refused = await http.patch(
            path,
            json={"agent_greetings": False},
            headers=people.headers(Persona.MEMBER),
        )
        untouched = await _metadata(session_factory, room_id)
        off = await http.patch(
            path, json={"agent_greetings": False}, headers=people.headers(Persona.OWNER)
        )
        stored_off = await _metadata(session_factory, room_id)
        on = await http.patch(
            path, json={"agent_greetings": True}, headers=people.headers(Persona.OWNER)
        )
        stored_on = await _metadata(session_factory, room_id)

    assert refused.status_code == 403, refused.text
    assert AGENT_GREETINGS_KEY not in untouched
    assert off.status_code == 200, off.text
    assert off.json()["agent_greetings"] is False
    assert stored_off[AGENT_GREETINGS_KEY] is False
    assert on.status_code == 200, on.text
    assert on.json()["agent_greetings"] is True
    # On is the key's absence, as for a room made with greetings on.
    assert AGENT_GREETINGS_KEY not in stored_on

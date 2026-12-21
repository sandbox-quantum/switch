"""A private skill on a room goes when its owner stops taking part in the
room, against real Postgres.

It reaches only its owner's agents, so once they are gone from the room it
reaches nobody, nobody else may see it, and it would still count toward the
room's limit. Every way out takes it off in the same transaction: leaving
(or being removed), their last agent going, the room handed on, and leaving
the workspace. The room is told, unnamed, once that commits. A shared skill
stays: it still reaches everyone else.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.transfer import transfer_ownership
from switch_core.authz import Principal
from switch_core.db.models import TENANT_ZERO_ID, Room, Skill, User, room_agents
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway import dependencies
from switch_core.organization_access import _hand_over_to_heir
from switch_core.room_skill_notices import settle_room_notices
from tests.conftest import TEST_KEYRING
from tests.switch_core.bridges.agent.test_room_skill_tools import _Admin, _Lifecycle
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.test_room_admins import _in_room, _person, _room

_ROOMS = RoomStore()
_SKILLS = SkillStore()


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> _Admin:
    poster = _Admin()
    monkeypatch.setitem(dependencies._state, "client_lifecycle", _Lifecycle(poster))
    return poster


async def _skill(session: AsyncSession, owner: User, slug: str, *, shared: bool) -> str:
    skill = (
        await _SKILLS.create_with_files(
            session, Skill(owner_id=owner.id, slug=slug, title=slug), content="# x\n"
        )
    ).skill
    if shared:
        await _SKILLS.set_read_visibility(session, skill, "public")
    return skill.id


async def _on_room(session: AsyncSession, room: Room) -> list[str]:
    return sorted(
        a.skill.slug for a in await _SKILLS.list_room_attachments(session, [room.id])
    )


async def _world(
    factory: async_sessionmaker[AsyncSession],
) -> dict[str, Any]:
    """Olivia's room; Max is in it, with a private and a shared skill on it."""
    async with factory() as session:
        olivia = await _person(session, "olivia")
        max_ = await _person(session, "max")
        room = await _room(session, olivia)
        client = await _in_room(session, max_, room)
        await _SKILLS.attach_to_room(
            session,
            room.id,
            await _skill(session, max_, "maxs-own", shared=False),
            max_.id,
        )
        await _SKILLS.attach_to_room(
            session,
            room.id,
            await _skill(session, max_, "maxs-shared", shared=True),
            max_.id,
        )
        await session.commit()
    return {"olivia": olivia, "max": max_, "room": room, "client": client}


async def test_leaving_the_room_takes_their_private_skills_off(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    w = await _world(session_factory)
    async with session_factory() as session:
        assert await _ROOMS.remove_client(session, w["client"].id, w["room"].id)
        assert await _on_room(session, w["room"]) == ["maxs-shared"]
        await session.commit()
    await settle_room_notices()
    assert admin.sent == [
        (w["room"].transport_room_id, "🧩 a private skill was removed.")
    ]


async def test_a_rollback_keeps_the_skill_and_tells_nobody(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    w = await _world(session_factory)
    async with session_factory() as session:
        await _ROOMS.remove_client(session, w["client"].id, w["room"].id)
        await session.rollback()
        # A later commit on the same session tells nobody of what was undone.
        await session.commit()
    await settle_room_notices()
    async with session_factory() as session:
        assert await _on_room(session, w["room"]) == ["maxs-own", "maxs-shared"]
    assert admin.sent == []


async def test_their_last_agent_leaving_takes_them_and_their_skills_out(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    w = await _world(session_factory)
    async with session_factory() as session:
        # Max takes part through his agent alone.
        await _ROOMS.remove_client(session, w["client"].id, w["room"].id)
        await session.commit()
    async with session_factory() as session:
        bot = await add_agent(session, name="max-bot", owner_id=w["max"].id)
        await session.execute(
            room_agents.insert().values(room_id=w["room"].id, agent_id=bot.id)
        )
        await _SKILLS.attach_to_room(
            session,
            w["room"].id,
            await _skill(session, w["max"], "maxs-second", shared=False),
            w["max"].id,
        )
        await session.commit()
    admin.sent.clear()
    async with session_factory() as session:
        assert await _ROOMS.remove_agents(session, w["room"].id, [bot.id]) == 1
        assert await _on_room(session, w["room"]) == ["maxs-shared"]
        await session.commit()
    await settle_room_notices()
    assert admin.sent == [
        (w["room"].transport_room_id, "🧩 a private skill was removed.")
    ]


async def test_handing_the_room_on_takes_a_former_owners_private_skills_off(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    w = await _world(session_factory)
    async with session_factory() as session:
        olivias = await _skill(session, w["olivia"], "olivias-own", shared=False)
        await _SKILLS.attach_to_room(session, w["room"].id, olivias, w["olivia"].id)
        await session.commit()
    async with session_factory() as session:
        await transfer_ownership(
            session,
            tenant_id=TENANT_ZERO_ID,
            kind="room",
            resource_id=w["room"].id,
            new_owner_id=w["max"].id,
            caller=Principal(w["olivia"].id, is_admin=False, is_operator=False),
            keyring=TEST_KEYRING,
        )
        # Olivia took part only as its owner; Max is in it still.
        assert await _on_room(session, w["room"]) == ["maxs-own", "maxs-shared"]
        await session.commit()
    await settle_room_notices()
    assert admin.sent == [
        (w["room"].transport_room_id, "🧩 a private skill was removed.")
    ]


async def test_leaving_the_workspace_takes_all_their_skills_off_its_rooms(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    w = await _world(session_factory)
    async with session_factory() as session:
        await _hand_over_to_heir(
            session,
            tenant_id=TENANT_ZERO_ID,
            user_id=w["max"].id,
            actor_id=w["olivia"].id,
            reason="removed",
            organization_heir=None,
        )
        # His shared skill stopped being shared: neither reaches anyone now.
        assert await _on_room(session, w["room"]) == []
        await session.commit()
    await settle_room_notices()
    assert admin.sent == [
        (w["room"].transport_room_id, "🧩 a private skill was removed."),
        (w["room"].transport_room_id, "🧩 a private skill was removed."),
    ]

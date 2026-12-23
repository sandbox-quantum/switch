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
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.transfer import transfer_ownership
from switch_core.authz import Principal
from switch_core.db.models import (
    TENANT_ZERO_ID,
    ClientRoom,
    Room,
    Skill,
    User,
    room_agents,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway import dependencies
from switch_core.organization_access import _hand_over_to_heir
from switch_core.room_skill_notices import settle_room_notices
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, SkillLimits, set_skill_limits
from switch_core.skills_service import attach_skill_to_room
from tests.conftest import TEST_KEYRING
from tests.switch_core.bridges.agent.test_room_skill_tools import _Admin, _Lifecycle
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.skills_route_harness import gateway_client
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
    """Olivia's room; Max is in it, with two private skills and a shared one on it."""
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
            await _skill(session, max_, "maxs-other", shared=False),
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
        assert await _on_room(session, w["room"]) == [
            "maxs-other",
            "maxs-own",
            "maxs-shared",
        ]
    assert admin.sent == []


async def test_a_savepoint_rolled_back_tells_nobody_of_what_it_undid(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    """Nothing queues a room notice inside a savepoint today; should a change
    ever do so and its savepoint roll back while the transaction commits,
    the room isn't told of what never happened."""
    w = await _world(session_factory)
    async with session_factory() as session:
        savepoint = await session.begin_nested()
        await _ROOMS.remove_client(session, w["client"].id, w["room"].id)
        await savepoint.rollback()
        await session.commit()
    await settle_room_notices()
    assert admin.sent == []
    # What was queued outside it is still told.
    async with session_factory() as session:
        await _ROOMS.remove_client(session, w["client"].id, w["room"].id)
        savepoint = await session.begin_nested()
        await savepoint.rollback()
        await session.commit()
    await settle_room_notices()
    assert [body for _, body in admin.sent] == ["🧩 a private skill was removed."]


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
        assert await _on_room(session, w["room"]) == [
            "maxs-other",
            "maxs-own",
            "maxs-shared",
        ]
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
    # The shared one named, the private ones once, unnamed.
    assert admin.sent == [
        (
            w["room"].transport_room_id,
            "🧩 “maxs-shared” was removed; agents here no longer get it.",
        ),
        (w["room"].transport_room_id, "🧩 a private skill was removed."),
    ]


async def _only_through_an_agent(
    factory: async_sessionmaker[AsyncSession], w: dict[str, Any]
) -> Any:
    """Max leaves the room as a person; his agent stays, so he takes part
    through it alone, and his private skills stay with it."""
    async with factory() as session:
        bot = await add_agent(session, name="max-bot", owner_id=w["max"].id)
        await session.execute(
            room_agents.insert().values(room_id=w["room"].id, agent_id=bot.id)
        )
        await _ROOMS.remove_client(session, w["client"].id, w["room"].id)
        assert await _on_room(session, w["room"]) == [
            "maxs-other",
            "maxs-own",
            "maxs-shared",
        ]
        await session.commit()
    return bot


async def test_deleting_their_last_agent_takes_their_private_skills_off(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    w = await _world(session_factory)
    bot = await _only_through_an_agent(session_factory, w)
    async with session_factory() as session:
        await AgentStore().delete(session, bot.id)
        assert await _on_room(session, w["room"]) == ["maxs-shared"]
        await session.commit()
    await settle_room_notices()
    assert admin.sent == [
        (w["room"].transport_room_id, "🧩 a private skill was removed.")
    ]


async def test_handing_their_last_agent_on_takes_their_private_skills_off(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    w = await _world(session_factory)
    bot = await _only_through_an_agent(session_factory, w)
    async with session_factory() as session:
        await transfer_ownership(
            session,
            tenant_id=TENANT_ZERO_ID,
            kind="agent",
            resource_id=bot.id,
            new_owner_id=w["olivia"].id,
            caller=Principal(w["max"].id, is_admin=False, is_operator=False),
            keyring=TEST_KEYRING,
        )
        assert await _on_room(session, w["room"]) == ["maxs-shared"]
        await session.commit()
    await settle_room_notices()
    assert admin.sent == [
        (w["room"].transport_room_id, "🧩 a private skill was removed.")
    ]


async def _gone_by_an_unpruned_path(
    factory: async_sessionmaker[AsyncSession], w: dict[str, Any]
) -> None:
    """Max's membership goes the way nothing prunes (a chat account unlinked,
    say): his private skills are left behind."""
    async with factory() as session:
        await session.execute(
            delete(ClientRoom).where(ClientRoom.client_id == w["client"].id)
        )
        await session.commit()


async def test_an_absent_owner_unsharing_takes_it_off_the_room(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    """Rather than telling the room it now reaches his agents there, which
    he has none of."""
    w = await _world(session_factory)
    await _gone_by_an_unpruned_path(session_factory, w)
    async with session_factory() as session:
        shared = await _SKILLS.list_room_attachments(session, [w["room"].id])
        shared_id = next(a.skill.id for a in shared if a.skill.slug == "maxs-shared")
    async with gateway_client(
        session_factory,
        user_ref=[w["max"]],
        room_store=RoomStore(),
        client_lifecycle=dependencies._state["client_lifecycle"],
    ) as client:
        answer = await client.post(f"/gateway/skills/{shared_id}/unshare")
        assert answer.status_code == 200, answer.text
    await settle_room_notices()
    async with session_factory() as session:
        # Only the skill he unshared; the room saw it added, so it is named.
        assert await _on_room(session, w["room"]) == ["maxs-other", "maxs-own"]
    assert admin.sent == [
        (
            w["room"].transport_room_id,
            "🧩 “maxs-shared” was removed; agents here no longer get it.",
        )
    ]


async def test_unsharing_in_a_room_with_someone_elses_leftovers_says_it_went_private(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    """Olivia, in her room, unshares hers; Max's leftovers there don't stand
    in for her notice."""
    w = await _world(session_factory)
    await _gone_by_an_unpruned_path(session_factory, w)
    async with session_factory() as session:
        olivias = await _skill(session, w["olivia"], "olivias", shared=True)
        await _SKILLS.attach_to_room(session, w["room"].id, olivias, w["olivia"].id)
        await session.commit()
    async with gateway_client(
        session_factory,
        user_ref=[w["olivia"]],
        room_store=RoomStore(),
        client_lifecycle=dependencies._state["client_lifecycle"],
    ) as client:
        answer = await client.post(f"/gateway/skills/{olivias}/unshare")
        assert answer.status_code == 200, answer.text
    await settle_room_notices()
    async with session_factory() as session:
        assert "olivias" in await _on_room(session, w["room"])
    assert admin.sent == [
        (
            w["room"].transport_room_id,
            "🧩 olivia made “olivias” private; only olivia's agents get it now.",
        )
    ]


async def test_an_attach_first_clears_what_an_absent_owner_left(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin
) -> None:
    """The backstop: a room left full of private skills nobody gets still
    takes a new one."""
    w = await _world(session_factory)
    await _gone_by_an_unpruned_path(session_factory, w)
    async with session_factory() as session:
        olivias = await _skill(session, w["olivia"], "olivias", shared=False)
        await session.commit()
    set_skill_limits(SkillLimits(max_skills_per_room=3))
    try:
        async with session_factory() as session:
            _, added = await attach_skill_to_room(
                session,
                user_id=w["olivia"].id,
                room_id=w["room"].id,
                skill_id=olivias,
                attached_by_kind="user",
                telemetry=None,
            )
            assert added
            assert await _on_room(session, w["room"]) == ["maxs-shared", "olivias"]
            await session.commit()
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)

"""A deleted account's shared skill on someone else's room comes off it: the room's
agents are re-synced, and the room is told the skill went, never by whom."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import skill_delivery
from switch_core.accounts.deletion import Workspace
from switch_core.db.models import TENANT_ZERO_ID, Room, room_agents
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway import dependencies
from switch_core.room_skill_notices import settle_room_notices
from switch_core.skills_service import attach_skill_to_room, resolve_agents_room_skills
from tests.switch_core.accounts.test_account_deletion import (
    _agent,
    _deletion,
    _member,
    _user,
)
from tests.switch_core.accounts.test_leaving_with_shared_skills import (
    _Machines,
    _shared,
)
from tests.switch_core.bridges.agent.test_room_skill_tools import _Admin, _Lifecycle

_STORE = SkillStore()


async def test_a_deleted_accounts_skill_comes_off_rooms_and_the_room_is_told(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    machines = _Machines()
    monkeypatch.setattr(skill_delivery, "_notifier", machines)
    poster = _Admin()
    monkeypatch.setitem(dependencies._state, "client_lifecycle", _Lifecycle(poster))
    deletion, _protocol, _rooms = _deletion(session_factory)
    async with session_factory() as session:
        ada = await _user(session, "ada")
        grace = await _user(session, "grace")
        await _member(session, TENANT_ZERO_ID, ada, "member")
        await _member(session, TENANT_ZERO_ID, grace, "member")
        room_bot = await _agent(session, TENANT_ZERO_ID, grace, "grace-bot")
        room = Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name="graces",
            description="",
            owner_id=grace.id,
        )
        session.add(room)
        await session.flush()
        await session.execute(
            insert(room_agents).values(room_id=room.id, agent_id=room_bot.id)
        )
        await session.commit()
        postmortem = await _shared(session, ada, "postmortem")
        await attach_skill_to_room(
            session,
            user_id=grace.id,
            room_id=room.id,
            skill_id=postmortem,
            attached_by_kind="user",
            telemetry=None,
            store=_STORE,
        )
        await session.commit()
        before = (await resolve_agents_room_skills(session, [room_bot.id]))[room_bot.id]
        assert before.rooms
        machines.restarted.clear()
        machines.nudged.clear()
        poster.sent.clear()
        room_id, bot_id = room.id, room_bot.id

        workspaces = [Workspace(TENANT_ZERO_ID, "Default", "member")]
        assert await deletion.refusal(session, ada, workspaces) is None
        await deletion.delete(session, ada, workspaces, actor_id=ada.id)

    await settle_room_notices()
    async with session_factory() as session:
        on = await _STORE.list_room_attachments(session, [room_id])
        got = (await resolve_agents_room_skills(session, [bot_id])).get(bot_id)
    assert on == []
    assert got is None or got.rooms == {}
    assert any(bot_id in batch for batch in machines.restarted)
    # As when its owner leaves the workspace: named, never the person.
    assert [body for _room, body in poster.sent] == [
        "🧩 “postmortem” was removed; agents here no longer get it."
    ]


async def test_stopping_an_owners_sharing_names_the_agents_in_rooms_their_skills_are_on(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """What deleting an account, or its owner leaving, restarts: other people's
    agents in the rooms their skills are on, whatever else took them off."""
    async with session_factory() as session:
        ada = await _user(session, "ada")
        grace = await _user(session, "grace")
        await _member(session, TENANT_ZERO_ID, ada, "member")
        await _member(session, TENANT_ZERO_ID, grace, "member")
        room_bot = await _agent(session, TENANT_ZERO_ID, grace, "grace-bot")
        room = Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name="graces",
            description="",
            owner_id=grace.id,
        )
        session.add(room)
        await session.flush()
        await session.execute(
            insert(room_agents).values(room_id=room.id, agent_id=room_bot.id)
        )
        await session.commit()
        postmortem = await _shared(session, ada, "postmortem")
        await _STORE.attach_to_room(session, room.id, postmortem, grace.id)
        await session.commit()
        restart = await _STORE.stop_sharing_for_owner(session, ada.id, "deleted")
    assert room_bot.id in restart

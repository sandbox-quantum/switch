"""Putting a skill on a room at the moment something else changes it, against
real Postgres.

Each attach is held with its locks taken (the sharing switch, the room, the
skill) while the other change starts, then let go. Whichever lands second
sees the first: an unshare or the sharing switch re-syncs the agents an
attach just reached, and a second skill of the same name is refused.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Room, Skill, User, room_agents
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway import dependencies
from switch_core.gateway.skills import SkillSharingSetting, put_skill_sharing_setting
from switch_core.room_skill_notices import settle_room_notices
from switch_core.skill_delivery import set_skills_change_notifier
from switch_core.skills_service import (
    SkillAttachConflictError,
    attach_skill_to_room,
    resolve_agents_room_skills,
)
from tests.switch_core.bridges.agent.test_room_skill_tools import _Admin, _Lifecycle
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.test_skills_sharing_races import (
    _request,
    _unshare,
    _waiting_for_a_lock,
)
from tests.switch_core.gateway.test_skills_sharing_routes import (
    _member,
    _RecordingNotifier,
)
from tests.switch_core.skill_storage_harness import skill_storage_mode  # noqa: F401

pytestmark = pytest.mark.usefixtures("skill_storage_mode")

_STORE = SkillStore()


class _HeldAttach(SkillStore):
    """Stops a room attach just before it writes, its locks taken, until the
    test lets it go on."""

    def __init__(self) -> None:
        super().__init__()
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    async def attach_to_room(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        self.reached.set()
        await self.go.wait()
        return await super().attach_to_room(*args, **kwargs)


async def _world(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[User, User, str, str, str]:
    """Ada's shared skill; Grace's room, with Grace's agent in it."""
    async with factory() as session:
        ada = await _member(session, "ada")
        grace = await _member(session, "grace")
        bot = await add_agent(session, name="grace-bot", owner_id=grace.id)
        room = Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name="graces",
            description="",
            owner_id=grace.id,
        )
        session.add(room)
        await session.flush()
        await session.execute(
            insert(room_agents).values(room_id=room.id, agent_id=bot.id)
        )
        skill = (
            await _STORE.create_with_files(
                session,
                Skill(owner_id=ada.id, slug="alpha", title="alpha"),
                content="# a\n",
            )
        ).skill
        await _STORE.set_read_visibility(session, skill, "public")
        await session.commit()
        return ada, grace, bot.id, room.id, skill.id


def _attach(user: User, room_id: str, skill_id: str, store: SkillStore):  # type: ignore[no-untyped-def]
    async def go(session: AsyncSession) -> bool:
        _, added = await attach_skill_to_room(
            session,
            user_id=user.id,
            room_id=room_id,
            skill_id=skill_id,
            attached_by_kind="user",
            telemetry=None,
            store=store,
        )
        await session.commit()
        return added

    return go


async def test_an_unshare_waiting_on_an_attach_resyncs_the_agents_it_reached(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, grace, bot, room, skill = await _world(session_factory)
    poster = _Admin()
    monkeypatch.setitem(dependencies._state, "client_lifecycle", _Lifecycle(poster))
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        held = _HeldAttach()
        attach = _request(session_factory, _attach(grace, room, skill, held))
        await asyncio.wait_for(held.reached.wait(), 10)
        unshare = _request(session_factory, _unshare(skill, ada))
        await _waiting_for_a_lock(session_factory)
        held.go.set()
        assert await asyncio.wait_for(attach, 10) is True
        await asyncio.wait_for(unshare, 10)
        # The unshare ran second and saw the attachment. Ada takes no part in
        # Grace's room, so her now-private skill came off it, and the room was
        # told so by name; Grace's agent, re-synced, gets nothing of it.
        assert sum(bot in changed for changed in notifier.changed) >= 2
        await settle_room_notices()
        async with session_factory() as session:
            on = await _STORE.list_room_attachments(session, [room])
            got = (await resolve_agents_room_skills(session, [bot])).get(bot)
        assert on == []
        assert got is None or got.rooms == {}
        # Named: the room saw it added.
        assert [body for _room, body in poster.sent] == [
            "🧩 “alpha” was removed; agents here no longer get it."
        ]
    finally:
        set_skills_change_notifier(None)


async def test_the_sharing_switch_waiting_on_an_attach_resyncs_the_agents_it_reached(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _ada, grace, bot, room, skill = await _world(session_factory)
    async with session_factory() as session:
        admin = await _member(session, "dana")
        admin.role = "admin"
        await session.commit()
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        held = _HeldAttach()
        attach = _request(session_factory, _attach(grace, room, skill, held))
        await asyncio.wait_for(held.reached.wait(), 10)
        switch = _request(
            session_factory,
            lambda session: put_skill_sharing_setting(
                SkillSharingSetting(members_can_share_skills=False),
                admin,
                session,
                _STORE,
            ),
        )
        await _waiting_for_a_lock(session_factory)
        held.go.set()
        assert await asyncio.wait_for(attach, 10) is True
        await asyncio.wait_for(switch, 10)
        # Re-synced twice: by the attach, and again by the change after it.
        assert sum(bot in changed for changed in notifier.changed) == 2
        async with session_factory() as session:
            got = (await resolve_agents_room_skills(session, [bot]))[bot]
        assert got.rooms == {}
    finally:
        set_skills_change_notifier(None)


async def test_two_attaches_of_one_name_at_once_put_only_one_on(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _ada, grace, _bot, room, adas = await _world(session_factory)
    async with session_factory() as session:
        graces = (
            await _STORE.create_with_files(
                session,
                Skill(owner_id=grace.id, slug="alpha", title="alpha"),
                content="# g\n",
            )
        ).skill.id
        await session.commit()
    held = _HeldAttach()
    first = _request(session_factory, _attach(grace, room, adas, held))
    await asyncio.wait_for(held.reached.wait(), 10)
    second = _request(session_factory, _attach(grace, room, graces, _STORE))
    await _waiting_for_a_lock(session_factory)
    held.go.set()
    assert await asyncio.wait_for(first, 10) is True
    with pytest.raises(SkillAttachConflictError):
        await asyncio.wait_for(second, 10)
    async with session_factory() as session:
        on = await _STORE.list_room_attachments(session, [room])
    assert [a.skill.id for a in on] == [adas]


async def test_an_admin_removal_waiting_on_an_attach_resyncs_and_tells_the_room(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace admin removes Ada's shared skill while Grace's attach of it
    to her room holds its locks. The removal reads the rooms the skill is on
    only once it has the skill's lock, so it sees that attach: Grace's agent
    is re-synced and the room is told the skill went."""
    from switch_core.gateway.skills import remove_skill_from_workspace

    ada, grace, bot, room, skill = await _world(session_factory)
    poster = _Admin()
    monkeypatch.setitem(dependencies._state, "client_lifecycle", _Lifecycle(poster))
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)

    async def remove(session: AsyncSession) -> None:
        await remove_skill_from_workspace(skill, ada, session, _STORE)

    try:
        held = _HeldAttach()
        attach = _request(session_factory, _attach(grace, room, skill, held))
        await asyncio.wait_for(held.reached.wait(), 10)
        removal = _request(session_factory, remove)
        await _waiting_for_a_lock(session_factory)
        held.go.set()
        assert await asyncio.wait_for(attach, 10) is True
        await asyncio.wait_for(removal, 10)
        # Re-synced by the attach, then again by the removal.
        assert sum(bot in changed for changed in notifier.changed) >= 2
        await settle_room_notices()
        assert [body for _room, body in poster.sent] == [
            "🧩 “alpha” was deleted; agents here no longer get it."
        ]
    finally:
        set_skills_change_notifier(None)


async def test_an_admin_removal_while_sharing_is_off_doesnt_name_the_skill(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With sharing off a shared skill is nobody else's to see, so the room it
    is taken off is told only that a private skill went."""
    from switch_core.gateway.skills import remove_skill_from_workspace

    ada, grace, _bot, room, skill = await _world(session_factory)
    async with session_factory() as session:
        await attach_skill_to_room(
            session,
            user_id=grace.id,
            room_id=room,
            skill_id=skill,
            attached_by_kind="user",
            telemetry=None,
            store=_STORE,
        )
        await session.commit()
    poster = _Admin()
    monkeypatch.setitem(dependencies._state, "client_lifecycle", _Lifecycle(poster))
    set_skills_change_notifier(_RecordingNotifier())
    try:
        async with session_factory() as session:
            await put_skill_sharing_setting(
                SkillSharingSetting(members_can_share_skills=False),
                ada,
                session,
                _STORE,
            )
        await settle_room_notices()
        poster.sent.clear()
        async with session_factory() as session:
            await remove_skill_from_workspace(skill, ada, session, _STORE)
        await settle_room_notices()
        assert [body for _room, body in poster.sent] == [
            "🧩 a private skill was removed."
        ]
        assert all("alpha" not in body for _room, body in poster.sent)
    finally:
        set_skills_change_notifier(None)

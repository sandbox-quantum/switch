"""Which of an agent's rooms give it their skills first, on real Postgres.

An agent gets its rooms' skills from its most recently used active rooms, up
to the cap. A connect records when, at most every ten minutes; a connect that
moves a room past the cap back inside it re-syncs the agent in the same
transaction. An archived room gives nothing and doesn't count.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.db.models import TENANT_ZERO_ID, Room, Skill, User, room_agents
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.feature_flags import SKILLS
from switch_core.skill_delivery import set_skills_change_notifier
from switch_core.skill_limits import (
    DEFAULT_SKILL_LIMITS,
    SkillLimits,
    set_skill_limits,
)
from switch_core.skills_service import note_rooms_used, resolve_agents_room_skills
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.test_skills_sharing_routes import _RecordingNotifier

_STORE = SkillStore()
_T0 = datetime(2026, 1, 1, tzinfo=UTC)


async def _room_with_skill(
    session: AsyncSession, owner: User, agent_id: str, made: datetime, slug: str
) -> tuple[str, str]:
    room = Room(
        transport_room_id=f"!{uuid.uuid4().hex}:test",
        name=slug,
        description="",
        owner_id=owner.id,
        created_at=made,
    )
    session.add(room)
    await session.flush()
    await session.execute(
        insert(room_agents).values(room_id=room.id, agent_id=agent_id)
    )
    skill = (
        await _STORE.create_with_files(
            session, Skill(owner_id=owner.id, slug=slug, title=slug), content="# x\n"
        )
    ).skill
    await _STORE.attach_to_room(session, room.id, skill.id, owner.id)
    return room.id, skill.id


async def _used_at(
    session: AsyncSession, agent_id: str, room_id: str
) -> datetime | None:
    return (
        await session.execute(
            select(room_agents.c.last_connected_at).where(
                room_agents.c.agent_id == agent_id, room_agents.c.room_id == room_id
            )
        )
    ).scalar_one()


async def test_a_connect_records_when_at_most_every_ten_minutes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        ada = await add_user(session, name="ada")
        bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        room_id, _ = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
        await session.commit()

    async with session_factory() as session:
        await note_rooms_used(session, bot.id, [room_id])
        await session.commit()
        first = await _used_at(session, bot.id, room_id)
    assert first is not None

    async with session_factory() as session:
        await note_rooms_used(session, bot.id, [room_id])
        await session.commit()
        assert await _used_at(session, bot.id, room_id) == first  # not written again

    async with session_factory() as session:
        await session.execute(
            update(room_agents)
            .where(room_agents.c.agent_id == bot.id)
            .values(last_connected_at=first - timedelta(minutes=11))
        )
        await session.commit()
        await note_rooms_used(session, bot.id, [room_id])
        await session.commit()
        later = await _used_at(session, bot.id, room_id)
    assert later is not None and later > first - timedelta(minutes=11)


async def test_past_the_cap_the_most_recent_rooms_win_and_a_connect_moves_one_in(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    set_skill_limits(SkillLimits(max_skill_rooms_per_agent=1))
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        async with session_factory() as session:
            ada = await add_user(session, name="ada")
            bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
            older, alpha = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
            newer, beta = await _room_with_skill(
                session, ada, bot.id, _T0 + timedelta(days=1), "beta"
            )
            await session.commit()

        async with session_factory() as session:
            got = (await resolve_agents_room_skills(session, [bot.id]))[bot.id]
        assert got.rooms == {newer: [beta]}
        assert got.status[(older, alpha)] == "over_count"

        # The agent connects to the older room: it moves inside the cap, and
        # the agent is re-synced in the same transaction.
        async with session_factory() as session:
            await note_rooms_used(session, bot.id, [older])
            assert notifier.changed == [[bot.id]]
            assert notifier.nudged == []
            await session.commit()
        assert notifier.nudged == [{bot.id: 2}]
        async with session_factory() as session:
            got = (await resolve_agents_room_skills(session, [bot.id]))[bot.id]
        assert got.rooms == {older: [alpha]}
        assert got.status[(newer, beta)] == "over_count"

        # A connect to the room already inside it changes nothing it gets.
        notifier.changed.clear()
        async with session_factory() as session:
            await session.execute(
                update(room_agents)
                .where(room_agents.c.agent_id == bot.id)
                .values(last_connected_at=None)
            )
            await session.execute(
                update(room_agents)
                .where(room_agents.c.room_id == older)
                .values(last_connected_at=datetime.now(UTC) - timedelta(hours=1))
            )
            await session.commit()
            await note_rooms_used(session, bot.id, [older])
            await session.commit()
        assert notifier.changed == []
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)
        set_skills_change_notifier(None)


async def test_an_archived_room_gives_nothing_and_doesnt_count(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    set_skill_limits(SkillLimits(max_skill_rooms_per_agent=1))
    try:
        async with session_factory() as session:
            ada = await add_user(session, name="ada")
            bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
            older, alpha = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
            newer, _beta = await _room_with_skill(
                session, ada, bot.id, _T0 + timedelta(days=1), "beta"
            )
            archived = await session.get(Room, newer)
            assert archived is not None
            archived.archived_at = datetime.now(UTC)
            await session.commit()

        async with session_factory() as session:
            got = (await resolve_agents_room_skills(session, [bot.id]))[bot.id]
        assert got.rooms == {older: [alpha]}
        assert not any(room_id == newer for room_id, _ in got.status)
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)


async def test_the_controllers_placement_report_records_the_rooms_used(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """What the placements route calls on the agent core."""
    async with session_factory() as session:
        ada = await add_user(session, name="ada")
        bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        room_id, _ = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
        await session.commit()
    core = object.__new__(AgentCore)
    core.session_factory = session_factory  # type: ignore[attr-defined]
    # Skills off: nothing is written.
    core.config = SimpleNamespace(feature_flags={})  # type: ignore[attr-defined]
    await core.note_rooms_used(TENANT_ZERO_ID, bot.id, {room_id})
    async with session_factory() as session:
        assert await _used_at(session, bot.id, room_id) is None
    core.config = SimpleNamespace(feature_flags={SKILLS: True})  # type: ignore[attr-defined]
    await core.note_rooms_used(TENANT_ZERO_ID, bot.id, {room_id})
    async with session_factory() as session:
        assert await _used_at(session, bot.id, room_id) is not None


async def test_past_the_room_skill_count_a_connect_that_moves_a_room_in_resyncs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Under the room cap but over the room-skill count: the connect still
    changes which rooms are inside."""
    set_skill_limits(
        SkillLimits(max_room_skills_per_agent=1, max_skill_rooms_per_agent=10)
    )
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        async with session_factory() as session:
            ada = await add_user(session, name="ada")
            bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
            older, alpha = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
            newer, beta = await _room_with_skill(
                session, ada, bot.id, _T0 + timedelta(days=1), "beta"
            )
            await session.commit()
        async with session_factory() as session:
            got = (await resolve_agents_room_skills(session, [bot.id]))[bot.id]
        assert got.rooms == {newer: [beta]}
        assert got.status[(older, alpha)] == "over_count"
        async with session_factory() as session:
            await note_rooms_used(session, bot.id, [older])
            await session.commit()
        assert notifier.changed == [[bot.id]]
        async with session_factory() as session:
            got = (await resolve_agents_room_skills(session, [bot.id]))[bot.id]
        assert got.rooms == {older: [alpha]}
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)
        set_skills_change_notifier(None)


async def test_archiving_or_bringing_back_a_room_with_skills_resyncs_its_agents(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        async with session_factory() as session:
            ada = await add_user(session, name="ada")
            bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
            room_id, _ = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
            bare = Room(
                transport_room_id=f"!{uuid.uuid4().hex}:test",
                name="bare",
                description="",
                owner_id=ada.id,
            )
            session.add(bare)
            await session.flush()
            await session.execute(
                insert(room_agents).values(room_id=bare.id, agent_id=bot.id)
            )
            await session.commit()
        store = RoomStore()
        # Archiving twice changes nothing the second time; bringing it back does.
        for archived, resynced in ((True, [[bot.id]]), (True, []), (False, [[bot.id]])):
            notifier.changed.clear()
            async with session_factory() as session:
                await store.set_archived(session, room_id, archived)
                await session.commit()
            assert notifier.changed == resynced
        notifier.changed.clear()
        async with session_factory() as session:
            await store.set_archived_many(session, [room_id, bare.id], True)
            await session.commit()
        # Only the room with skills re-syncs anyone.
        assert notifier.changed == [[bot.id]]
    finally:
        set_skills_change_notifier(None)


async def test_a_connect_reads_no_skill_content(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which rooms are inside the counts depends on which skills are on them,
    not on what is in them: a connect that writes reads none of it."""
    set_skill_limits(SkillLimits(max_skill_rooms_per_agent=1))
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        async with session_factory() as session:
            ada = await add_user(session, name="ada")
            bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
            older, _ = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
            await _room_with_skill(
                session, ada, bot.id, _T0 + timedelta(days=1), "beta"
            )
            await session.commit()
        reads: list[object] = []
        real = SkillStore._bundles_as_delivered

        async def counted(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            reads.append(args)
            return await real(self, *args, **kwargs)

        monkeypatch.setattr(SkillStore, "_bundles_as_delivered", counted)
        async with session_factory() as session:
            await note_rooms_used(session, bot.id, [older])
            await session.commit()
        assert reads == []
        assert notifier.changed == [[bot.id]]  # and it still saw the move
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)
        set_skills_change_notifier(None)


async def test_a_device_without_room_skills_gets_them_by_index_and_asks_no_update(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """No released controller sends `skills.rooms` yet: a managed agent on a
    device without it gets its rooms' skills through the index and
    read_skill, and nobody is told to update a device that has no update."""
    from switch_core.bridges.agent.operations.room_skills import _needs_update
    from switch_core.skills_service import agents_needing_device_update
    from tests.switch_core.gateway.test_room_skills_routes import _on_an_old_device

    async with session_factory() as session:
        ada = await add_user(session, name="ada")
        bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        room_id, skill_id = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
        await session.commit()
    await _on_an_old_device(session_factory, bot.id, ada)
    async with session_factory() as session:
        got = (await resolve_agents_room_skills(session, [bot.id]))[bot.id]
        assert got.status[(room_id, skill_id)] == "index_only"
        assert await agents_needing_device_update(session, [bot.id]) == set()
        assert await _needs_update(session, room_id, ada.id) == ([], 0)


async def test_the_index_reads_no_content_and_read_skill_reads_it_once(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from switch_core.feature_flags import SKILLS
    from switch_core.skills_service import room_skill_content, room_skill_index

    async with session_factory() as session:
        ada = await add_user(session, name="ada")
        bot = await add_agent(session, name="ada-bot", owner_id=ada.id)
        room_id, _ = await _room_with_skill(session, ada, bot.id, _T0, "alpha")
        await session.commit()
    reads: list[object] = []
    real = SkillStore._bundles_as_delivered

    async def counted(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        reads.append(args)
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(SkillStore, "_bundles_as_delivered", counted)
    async with session_factory() as session:
        index = await room_skill_index(session, bot.id, room_id, flags={SKILLS: True})
        assert [entry["name"] for entry in index or []] == ["alpha"]
        assert reads == []
        got = await room_skill_content(session, bot.id, room_id, "alpha")
        assert got is not None and got["name"] == "alpha"
        assert len(reads) == 1

"""The server reads only the room skills it sends.

An agent in many rooms is offered far more skills than it gets: its most
recently used rooms fill its room-skill limit and the rest are not sent.
Deciding which go needs only what is known of each skill without its files
(owner, sharing, name, when attached, when each room was last used), so the
files are read for the skills sent and nothing else: for its device's
assignment and each download, for `read_skill`, and for a room's Skills list
or the agent's page (`load_room_skill_inputs`).
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, Room, Tenant, User, room_agents
from switch_core.db.stores import skill_store as skill_store_module
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import SkillCreateRequest, create_skill
from switch_core.skill_limits import (
    DEFAULT_SKILL_LIMITS,
    get_skill_limits,
    set_skill_limits,
)
from switch_core.skills_service import (
    load_room_skill_inputs,
    resolve_agents_room_skills,
    room_skill_content,
    room_skill_pieces_for,
)
from tests.switch_core.management.harness import add_member, build_harness
from tests.switch_core.management.test_room_skill_pieces import _device
from tests.switch_core.management.test_skill_pieces_route import (
    _agent,
    _definitions,
    _fetch,
)

_STORE = SkillStore()
_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_ROOMS = 40
_PER_ROOM = 4


@pytest.fixture
def decoded(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The id of each skill whose files the server decodes, in order."""
    seen: list[str] = []
    real = skill_store_module._decode_bundle

    def counting(skill: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(skill.id)
        return real(skill, *args, **kwargs)

    monkeypatch.setattr(skill_store_module, "_decode_bundle", counting)
    yield seen


async def _skill(session: AsyncSession, owner: User, slug: str) -> str:
    skill = await create_skill(
        SkillCreateRequest(slug=slug, content=f"# {slug}\n\nDo {slug}.\n"),
        owner,
        session,
        _STORE,
    )
    return skill.id


async def test_only_the_room_skills_sent_are_read(
    session_factory: async_sessionmaker[AsyncSession],
    decoded: list[str],
    limits_put_back: None,
) -> None:
    set_skill_limits(
        dataclasses.replace(DEFAULT_SKILL_LIMITS, max_room_skills_per_agent=32)
    )
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.session_factory() as session:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == TENANT_ZERO_ID)
            .values(members_can_share_skills=True)
        )
        await session.commit()
    async with harness.client() as client:
        device = await _device(harness, client, ada, rooms=True)
        agent_id = await _agent(client, ada, device, "ada-bot")
        rooms: list[str] = []
        async with harness.session_factory() as session:
            for r in range(_ROOMS):
                room = Room(
                    transport_room_id=f"!{uuid.uuid4().hex}:test",
                    name=f"room-{r:02d}",
                    description="",
                    owner_id=ada.id,
                    created_at=_T0 + timedelta(days=r),
                )
                session.add(room)
                await session.flush()
                await session.execute(
                    insert(room_agents).values(room_id=room.id, agent_id=agent_id)
                )
                rooms.append(room.id)
                for s in range(_PER_ROOM):
                    skill_id = await _skill(session, ada, f"r{r:02d}-s{s}")
                    await _STORE.attach_to_room(session, room.id, skill_id, ada.id)
            await session.commit()

        async with harness.session_factory() as session:
            sent_rooms = (await resolve_agents_room_skills(session, [agent_id]))[
                agent_id
            ].rooms
        sent = {skill_id for ids in sent_rooms.values() for skill_id in ids}
        # The newest rooms fill the limit; most of what is offered isn't sent.
        assert len(sent) == 32
        assert len(sent) < _ROOMS * _PER_ROOM / 4

        decoded.clear()
        [definition] = (await _definitions(client, device)).values()
        assert set(decoded) <= sent, "the assignment read skills it doesn't send"

        listed = definition["skill_index"]["skills"]
        decoded.clear()
        got = await _fetch(client, device, agent_id, listed[-1]["digest"])
        assert got.status_code == 200, got.text
        assert set(decoded) <= sent, "a download read skills it doesn't send"

        async with harness.session_factory() as session:
            decoded.clear()
            inputs = await load_room_skill_inputs(session, [agent_id])
            assert inputs.resolve()[agent_id].rooms == sent_rooms
            assert set(decoded) <= sent, "the Skills list read skills it doesn't send"

            decoded.clear()
            newest = rooms[-1]
            wire = await room_skill_content(session, agent_id, newest, "r39-s0")
            assert wire is not None and wire["name"] == "r39-s0"
            assert len(decoded) == 1, "read_skill read more than the skill it returns"


@pytest.fixture
def limits_put_back() -> Iterator[None]:
    """A room-skill limit small enough to reach, put back after."""
    before = get_skill_limits()
    yield
    set_skill_limits(before)


def _broken(monkeypatch: pytest.MonkeyPatch, *slugs: str) -> None:
    """The server can't render these skills' SKILL.md."""
    real = skill_store_module.render_skill_markdown_cached

    def refuse(slug: str, description: str, content: str) -> str:
        if slug in slugs:
            raise ValueError("cannot render")
        return real(slug, description, content)

    monkeypatch.setattr(skill_store_module, "render_skill_markdown_cached", refuse)


async def _agent_in_rooms(
    session_factory: async_sessionmaker[AsyncSession], rooms: list[list[str]]
) -> tuple[str, list[str], dict[str, str]]:
    """An agent in a room per entry of `rooms`, newest first, each with those
    skills attached in order: its id, the rooms' ids and the skills' ids by
    name."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        device = await _device(harness, client, ada, rooms=True)
        agent_id = await _agent(client, ada, device, "ada-bot")
    room_ids: list[str] = []
    skill_ids: dict[str, str] = {}
    async with harness.session_factory() as session:
        for at, names in enumerate(rooms):
            room = Room(
                transport_room_id=f"!{uuid.uuid4().hex}:test",
                name=f"room-{at}",
                description="",
                owner_id=ada.id,
                created_at=_T0 - timedelta(days=at),
            )
            session.add(room)
            await session.flush()
            await session.execute(
                insert(room_agents).values(room_id=room.id, agent_id=agent_id)
            )
            room_ids.append(room.id)
            for name in names:
                skill_ids[name] = await _skill(session, ada, name)
                await _STORE.attach_to_room(session, room.id, skill_ids[name], ada.id)
        await session.commit()
    return agent_id, room_ids, skill_ids


async def test_a_sent_skill_that_wont_load_gives_its_place_to_the_next(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    limits_put_back: None,
) -> None:
    """Decided first as if a1 loads, a1 and a2 fill the limit of 2; a1 then
    won't load, so the decision is made again without it, and b1 is sent in
    its place, as when every file was read first."""
    set_skill_limits(
        dataclasses.replace(DEFAULT_SKILL_LIMITS, max_room_skills_per_agent=2)
    )
    agent_id, (a, b), ids = await _agent_in_rooms(
        session_factory, [["a1", "a2"], ["b1"]]
    )
    _broken(monkeypatch, "a1")
    async with session_factory() as session:
        got = (await resolve_agents_room_skills(session, [agent_id]))[agent_id]
    assert got.rooms == {a: [ids["a2"]], b: [ids["b1"]]}
    assert got.status[(a, ids["a1"])] == "skill_unavailable"
    # And b1's files are read for its device, as for any skill sent.
    async with session_factory() as session:
        pieces = (await room_skill_pieces_for(session, [agent_id]))[agent_id]
    assert {room: [p.name for p in got] for room, got in pieces.items()} == {
        a: ["a2"],
        b: ["b1"],
    }
    assert b"Do b1." in pieces[b][0].files["SKILL.md"]


async def test_a_broken_skill_in_a_room_past_the_limit_isnt_known_to_be(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    limits_put_back: None,
) -> None:
    """The accepted corner: files are read only for what is sent, so a broken
    skill in a room past the limit isn't found out. That room stays past it,
    though without the broken skill it would fit (a1, a2 and b2 make 3), and
    the broken one shows as over the count, not as unavailable. Nothing is
    sent that shouldn't be."""
    set_skill_limits(
        dataclasses.replace(DEFAULT_SKILL_LIMITS, max_room_skills_per_agent=3)
    )
    agent_id, (a, b), ids = await _agent_in_rooms(
        session_factory, [["a1", "a2"], ["b1", "b2"]]
    )
    _broken(monkeypatch, "b1")
    async with session_factory() as session:
        got = (await resolve_agents_room_skills(session, [agent_id]))[agent_id]
    assert got.rooms == {a: [ids["a1"], ids["a2"]]}
    assert got.status[(b, ids["b1"])] == "over_count"
    assert got.status[(b, ids["b2"])] == "over_count"

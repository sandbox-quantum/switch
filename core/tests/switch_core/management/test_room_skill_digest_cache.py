"""A room skill's download reads that one skill.

The assignment renders every room skill an agent is sent, and notes each
one's digest in a bounded in-process cache keyed by what the digest depends
on (`piece_digests.PieceDigestKey`). A download then works out, from metadata
as the assignment does, which skills the agent is sent, finds the requested
digest among those in the cache, and reads only that skill. Anything else (a
miss, a stale entry, a skill no longer sent) takes the path that reads every
skill sent, which can only find what the agent is sent.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import piece_digests
from switch_core.db.models import Room, User, room_agents
from switch_core.db.stores import skill_store as skill_store_module
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import SkillCreateRequest, create_skill
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    build_harness,
)
from tests.switch_core.management.test_room_skill_pieces import _device
from tests.switch_core.management.test_skill_pieces_route import (
    _agent,
    _attach,
    _definitions,
    _fetch,
)

_STORE = SkillStore()
_T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def decoded(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The slug of each skill whose files the server decodes, in order."""
    seen: list[str] = []
    real = skill_store_module._decode_bundle

    def counting(skill: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(skill.slug)
        return real(skill, *args, **kwargs)

    monkeypatch.setattr(skill_store_module, "_decode_bundle", counting)
    yield seen


@pytest.fixture(autouse=True)
def empty_cache() -> Iterator[None]:
    piece_digests.configure(piece_digests.DEFAULT_MAX_ENTRIES)
    yield
    piece_digests.configure(piece_digests.DEFAULT_MAX_ENTRIES)


async def _world(
    session_factory: async_sessionmaker[AsyncSession], rooms: int = 4
) -> tuple[Harness, User, EnrolledController, str, list[str]]:
    """Ada's agent on a device that takes room skills, with one skill of its
    own and `rooms` rooms of 3 skills each: its id and the rooms' ids."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        device = await _device(harness, client, ada, rooms=True)
        agent_id = await _agent(client, ada, device, "ada-bot")
    await _attach(harness, ada, agent_id, "runbook", "# Runbook\n")
    room_ids: list[str] = []
    async with harness.session_factory() as session:
        for r in range(rooms):
            room = Room(
                transport_room_id=f"!{uuid.uuid4().hex}:test",
                name=f"room-{r}",
                description="",
                owner_id=ada.id,
                created_at=_T0 + timedelta(days=r),
            )
            session.add(room)
            await session.flush()
            await session.execute(
                insert(room_agents).values(room_id=room.id, agent_id=agent_id)
            )
            room_ids.append(room.id)
            for s in range(3):
                skill = await create_skill(
                    SkillCreateRequest(
                        slug=f"r{r}-s{s}", content=f"# r{r}-s{s}\n\nDo it.\n"
                    ),
                    ada,
                    session,
                    _STORE,
                )
                await _STORE.attach_to_room(session, room.id, skill.id, ada.id)
        await session.commit()
    return harness, ada, device, agent_id, room_ids


def _room_skills(definition: dict[str, Any]) -> list[dict[str, Any]]:
    index = definition["skill_index"]
    own = {index["skills"][at]["name"] for at in index["own"]}
    return [s for s in index["skills"] if s["name"] not in own]


async def test_after_the_assignment_each_download_reads_one_skill(
    session_factory: async_sessionmaker[AsyncSession], decoded: list[str]
) -> None:
    harness, _ada, device, agent_id, _rooms = await _world(session_factory)
    async with harness.client() as client:
        [definition] = (await _definitions(client, device)).values()
        listed = _room_skills(definition)
        assert len(listed) == 12
        for skill in listed:
            decoded.clear()
            got = await _fetch(client, device, agent_id, skill["digest"])
            assert got.status_code == 200, got.text
            assert got.json()["name"] == skill["name"]
            assert decoded == [skill["name"]]


async def test_a_miss_falls_back_to_reading_what_is_sent_and_fills_the_cache(
    session_factory: async_sessionmaker[AsyncSession], decoded: list[str]
) -> None:
    harness, _ada, device, agent_id, _rooms = await _world(session_factory)
    async with harness.client() as client:
        [definition] = (await _definitions(client, device)).values()
        listed = _room_skills(definition)
        # A process that hasn't served this agent's assignment.
        piece_digests.configure(piece_digests.DEFAULT_MAX_ENTRIES)
        decoded.clear()
        got = await _fetch(client, device, agent_id, listed[0]["digest"])
        assert got.status_code == 200, got.text
        assert len(decoded) > 1
        decoded.clear()
        got = await _fetch(client, device, agent_id, listed[1]["digest"])
        assert got.status_code == 200, got.text
        assert decoded == [listed[1]["name"]]


def test_the_cache_keeps_at_most_its_size_dropping_the_least_recently_used() -> None:
    cache = piece_digests.PieceDigestCache(2)
    a, b, c = (piece_digests.PieceDigestKey(s, "x", "author", 1) for s in "abc")
    cache.put(a, "da")
    cache.put(b, "db")
    assert cache.get(a) == "da"  # a is now the most recently used
    cache.put(c, "dc")
    assert len(cache) == 2
    assert cache.get(b) is None
    assert (cache.get(a), cache.get(c)) == ("da", "dc")
    off = piece_digests.PieceDigestCache(0)
    off.put(a, "da")
    assert off.get(a) is None


async def test_a_renderer_change_misses_rather_than_serving_an_old_digest(
    session_factory: async_sessionmaker[AsyncSession],
    decoded: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _ada, device, agent_id, _rooms = await _world(session_factory)
    async with harness.client() as client:
        [definition] = (await _definitions(client, device)).values()
        listed = _room_skills(definition)
        monkeypatch.setattr(
            piece_digests, "RENDER_VERSION", piece_digests.RENDER_VERSION + 1
        )
        decoded.clear()
        got = await _fetch(client, device, agent_id, listed[0]["digest"])
        assert got.status_code == 200, got.text
        assert len(decoded) > 1


async def test_a_skill_no_longer_sent_isnt_served_from_the_cache(
    session_factory: async_sessionmaker[AsyncSession], decoded: list[str]
) -> None:
    harness, _ada, device, agent_id, rooms = await _world(session_factory)
    async with harness.client() as client:
        [definition] = (await _definitions(client, device)).values()
        listed = _room_skills(definition)
        gone = next(s for s in listed if s["name"] == "r0-s0")
        async with harness.session_factory() as session:
            [attachment] = [
                a
                for a in await _STORE.list_room_attachments(session, [rooms[0]])
                if a.skill.slug == "r0-s0"
            ]
            assert await _STORE.detach_from_room(session, rooms[0], attachment.skill.id)
            await session.commit()
        got = await _fetch(client, device, agent_id, gone["digest"])
        assert got.status_code == 404


async def test_a_wrong_digest_in_the_cache_falls_back_to_the_right_piece(
    session_factory: async_sessionmaker[AsyncSession], decoded: list[str]
) -> None:
    """Every other sent skill's entry names the digest of the one asked for
    (as a stale or corrupt entry could): the piece built for the first match
    doesn't have that digest, so it isn't sent, and the long way finds the
    skill that does."""
    harness, _ada, device, agent_id, _rooms = await _world(session_factory)
    async with harness.client() as client:
        [definition] = (await _definitions(client, device)).values()
        wanted = _room_skills(definition)[-1]
        cache = piece_digests.cache()
        entries = cache._entries
        assert entries
        for entry, digest in list(entries.items()):
            if digest == wanted["digest"]:
                del entries[entry]
            else:
                entries[entry] = wanted["digest"]
        decoded.clear()
        got = await _fetch(client, device, agent_id, wanted["digest"])
        assert got.status_code == 200, got.text
        assert got.json()["name"] == wanted["name"]
        assert len(decoded) > 1


async def test_a_download_gives_another_owners_agent_only_what_it_may_have(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Ada's and Bob's agents share a room, and both assignments have filled
    the cache with every digest of every form. Bob's agent gets a shared
    skill of Ada's only with its header cut down, never the author's form;
    and a skill of Bob's made private after the assignments is no longer
    Ada's agent's to download."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    bob = await add_member(harness.session_factory, "bob")
    async with harness.client() as client:
        ada_dev = await _device(harness, client, ada, rooms=True)
        bob_dev = await _device(harness, client, bob, rooms=True)
        ada_bot = await _agent(client, ada, ada_dev, "ada-bot")
        bob_bot = await _agent(client, bob, bob_dev, "bob-bot")
        async with harness.session_factory() as session:
            room = Room(
                transport_room_id=f"!{uuid.uuid4().hex}:test",
                name="shared-room",
                description="",
                owner_id=ada.id,
            )
            session.add(room)
            await session.flush()
            await session.execute(
                insert(room_agents).values(
                    [{"room_id": room.id, "agent_id": a} for a in (ada_bot, bob_bot)]
                )
            )
            skill_ids: dict[str, str] = {}
            for owner, slug in ((ada, "ada-shared"), (bob, "bob-shared")):
                skill = await create_skill(
                    SkillCreateRequest(
                        slug=slug,
                        content=f"---\nname: {slug}\ndescription: About {slug}\n"
                        f"allowed-tools: Bash\n---\n# {slug}\n\nDo it.\n",
                    ),
                    owner,
                    session,
                    _STORE,
                )
                row = await _STORE.get(session, skill.id)
                assert row is not None
                await _STORE.set_read_visibility(session, row, "public")
                await _STORE.attach_to_room(session, room.id, skill.id, owner.id)
                skill_ids[slug] = skill.id
            await session.commit()

        def digests(definition: dict[str, Any]) -> dict[str, str]:
            return {s["name"]: s["digest"] for s in definition["skill_index"]["skills"]}

        ada_sees = digests((await _definitions(client, ada_dev))[ada_bot])
        bob_sees = digests((await _definitions(client, bob_dev))[bob_bot])
        # The author's form and the cut-down form are different pieces.
        assert ada_sees["ada-shared"] != bob_sees["ada-shared"]
        got = await _fetch(client, bob_dev, bob_bot, bob_sees["ada-shared"])
        assert got.status_code == 200, got.text
        assert (
            await _fetch(client, bob_dev, bob_bot, ada_sees["ada-shared"])
        ).status_code == 404

        assert (
            await _fetch(client, ada_dev, ada_bot, ada_sees["bob-shared"])
        ).status_code == 200
        async with harness.session_factory() as session:
            row = await _STORE.get(session, skill_ids["bob-shared"])
            assert row is not None
            await _STORE.set_read_visibility(session, row, "private")
            await session.commit()
        assert (
            await _fetch(client, ada_dev, ada_bot, ada_sees["bob-shared"])
        ).status_code == 404
        assert (
            await _fetch(client, bob_dev, bob_bot, bob_sees["bob-shared"])
        ).status_code == 200

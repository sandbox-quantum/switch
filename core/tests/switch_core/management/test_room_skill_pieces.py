"""Room skills on a device that takes them (`skills.pieces` and
`skills.rooms`): its assignment names each room's skills in the skill
index's `rooms` map, pooled with the agent's own, never inline; it downloads
each by digest through the same route; and an older device keeps getting
them only by name. What each agent gets is what the resolver sends it.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Room, User, room_agents
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import SkillCreateRequest, create_skill
from switch_core.skills_service import resolve_agents_room_skills
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    build_harness,
    enroll_console,
    ensure_connected,
    provider,
    status_report,
)
from tests.switch_core.management.test_skill_pieces_route import (
    _agent,
    _attach,
    _definitions,
    _fetch,
)

_STORE = SkillStore()


async def _device(
    harness: Harness, client: httpx.AsyncClient, owner: User, *, rooms: bool
) -> EnrolledController:
    controller = await enroll_console(
        harness, client, owner, device_id=uuid.uuid4().hex * 2
    )
    await ensure_connected(client, controller)
    report = status_report(1, providers=[provider("claude")])
    report["controller"]["features"] += ["skills.isolated", "skills.pieces"]
    if rooms:
        report["controller"]["features"].append("skills.rooms")
    status = await client.put(
        f"/v1/management/controllers/{controller.controller_id}/status",
        json=report,
        headers=controller.headers,
    )
    assert status.status_code == 200, status.text
    return controller


async def _room(harness: Harness, owner: User, *agent_ids: str) -> str:
    async with harness.session_factory() as session:
        room = Room(
            transport_room_id=f"!{uuid.uuid4().hex}:test",
            name="incidents",
            description="",
            owner_id=owner.id,
        )
        session.add(room)
        await session.flush()
        await session.execute(
            insert(room_agents).values(
                [{"room_id": room.id, "agent_id": a} for a in agent_ids]
            )
        )
        await session.commit()
        return room.id


async def _on_room(
    harness: Harness, owner: User, room_id: str, slug: str, *, shared: bool = False
) -> str:
    async with harness.session_factory() as session:
        skill = await create_skill(
            SkillCreateRequest(slug=slug, content=f"# {slug}\n\nDo {slug}.\n"),
            owner,
            session,
            _STORE,
        )
        if shared:
            row = await _STORE.get(session, skill.id)
            assert row is not None
            await _STORE.set_read_visibility(session, row, "public")
        await _STORE.attach_to_room(session, room_id, skill.id, owner.id)
        await session.commit()
        return skill.id


def _room_names(definition: dict[str, Any], room_id: str) -> list[str]:
    index = definition["skill_index"]
    return [
        index["skills"][at]["name"] for at in index.get("rooms", {}).get(room_id, [])
    ]


async def test_a_rooms_device_gets_each_rooms_skills_in_its_index_and_downloads_them(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        device = await _device(harness, client, ada, rooms=True)
        agent_id = await _agent(client, ada, device, "ada-bot")
        await _attach(harness, ada, agent_id, "runbook", "# Runbook\n")
        first = await _room(harness, ada, agent_id)
        second = await _room(harness, ada, agent_id)
        await _on_room(harness, ada, first, "dow", shared=True)
        haiku = await _on_room(harness, ada, first, "thanks")
        # The same skill on both rooms: pooled once, named by both.
        async with harness.session_factory() as session:
            await _STORE.attach_to_room(session, second, haiku, ada.id)
            await session.commit()

        [definition] = (await _definitions(client, device)).values()
        index = definition["skill_index"]
        assert "skills" not in definition  # never inline
        assert [index["skills"][at]["name"] for at in index["own"]] == ["runbook"]
        assert sorted(_room_names(definition, first)) == ["dow", "thanks"]
        assert _room_names(definition, second) == ["thanks"]
        assert [s["name"] for s in index["skills"]].count("thanks") == 1

        for listed in index["skills"]:
            got = await _fetch(client, device, agent_id, listed["digest"])
            assert got.status_code == 200, got.text
            assert got.json()["name"] == listed["name"]

        async with harness.session_factory() as session:
            got = (await resolve_agents_room_skills(session, [agent_id]))[agent_id]
        assert set(got.status.values()) == {"sent"}


async def test_an_older_device_gets_no_room_skills_and_cant_fetch_them(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Without `skills.rooms` it keeps today's behaviour: the room's skills
    reach the agent by name only (index_only), never on disk."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        rooms_device = await _device(harness, client, ada, rooms=True)
        old_device = await _device(harness, client, ada, rooms=False)
        new_bot = await _agent(client, ada, rooms_device, "new-bot")
        old_bot = await _agent(client, ada, old_device, "old-bot")
        room = await _room(harness, ada, new_bot, old_bot)
        await _on_room(harness, ada, room, "dow")

        [new] = (await _definitions(client, rooms_device)).values()
        [old] = (await _definitions(client, old_device)).values()
        assert "rooms" not in old["skill_index"]
        [digest] = [s["digest"] for s in new["skill_index"]["skills"]]
        assert (await _fetch(client, old_device, old_bot, digest)).status_code == 404

        async with harness.session_factory() as session:
            got = await resolve_agents_room_skills(session, [new_bot, old_bot])
        assert set(got[new_bot].status.values()) == {"sent"}
        assert set(got[old_bot].status.values()) == {"index_only"}


async def test_only_what_the_resolver_sends_reaches_the_device(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Grace's private skill on the room never reaches Ada's agent; Ada's
    agent's own skill of a name wins over the room's; with skills off on the
    server, nothing."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    async with harness.client() as client:
        device = await _device(harness, client, ada, rooms=True)
        agent_id = await _agent(client, ada, device, "ada-bot")
        await _attach(harness, ada, agent_id, "dow", "# Mine\n")
        room = await _room(harness, ada, agent_id)
        secret = await _on_room(harness, grace, room, "secret-plan")
        theirs = await _on_room(harness, grace, room, "dow", shared=True)
        await _on_room(harness, grace, room, "handbook", shared=True)

        [definition] = (await _definitions(client, device)).values()
        assert _room_names(definition, room) == ["handbook"]
        names = [s["name"] for s in definition["skill_index"]["skills"]]
        assert "secret-plan" not in names
        # Its own dow, once: the room's isn't pooled.
        assert names.count("dow") == 1
        async with harness.session_factory() as session:
            got = (await resolve_agents_room_skills(session, [agent_id]))[agent_id]
        assert got.status[(room, secret)] == "owner_cannot_use"
        assert got.status[(room, theirs)] == "own_skill_same_name"

    off = build_harness(session_factory, skills=False)
    async with off.client() as client:
        assignment = await client.get(
            f"/v1/management/controllers/{device.controller_id}/assignment",
            headers=device.headers,
        )
        assert assignment.status_code == 200
        for entry in assignment.json()["agents"]:
            assert "rooms" not in entry["definition"].get("skill_index", {})


async def test_a_device_that_starts_taking_room_skills_is_told_to_pull_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A controller pulls its assignment when a status answer names a newer
    revision than it holds. A device updated to take room skills reports
    `skills.rooms` after its first pull, so that report must move the
    revision on, and the pull then gets the rooms map past the ETag."""
    harness = build_harness(session_factory, skills=True)
    ada = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        device = await _device(harness, client, ada, rooms=False)
        agent_id = await _agent(client, ada, device, "ada-bot")
        room = await _room(harness, ada, agent_id)
        await _on_room(harness, ada, room, "dow")
        path = f"/v1/management/controllers/{device.controller_id}/assignment"
        held = (await client.get(path, headers=device.headers)).json()["revision"]
        report = status_report(2, providers=[provider("claude")])
        report["controller"]["features"] += [
            "skills.isolated",
            "skills.pieces",
            "skills.rooms",
        ]
        status = await client.put(
            f"/v1/management/controllers/{device.controller_id}/status",
            json=report,
            headers=device.headers,
        )
        assert status.status_code == 200, status.text
        bumped = status.json()["assignment_revision"]
        assert bumped > held
        again = await client.get(path, headers=device.headers)
        assert "rooms" in again.json()["agents"][0]["definition"]["skill_index"]

        # The same features again (each report, a reconnect) move nothing,
        # so reporting can't set off pull after pull.
        for seq in (3, 4):
            report["seq"] = seq
            status = await client.put(
                f"/v1/management/controllers/{device.controller_id}/status",
                json=report,
                headers=device.headers,
            )
            assert status.status_code == 200, status.text
            assert status.json()["assignment_revision"] == bumped


def test_room_skills_share_the_index_ceiling_with_the_agents_own() -> None:
    """At the default limits an agent with its 16 own skills gets 200
    distinct room skills; room skills and its own still share one index of
    at most what a device takes (4096), and past what its own leave, the
    rest are over the count, as the Skills status shows."""
    from datetime import UTC, datetime

    from switch_core.room_skills import RoomAttachments, RoomSkill, resolve_room_skills
    from switch_core.skill_limits import (
        DEFAULT_SKILL_LIMITS,
        SKILL_INDEX_MAX_SKILLS,
    )

    now = datetime.now(UTC)

    def room(room_id: str, *names: str) -> RoomAttachments:
        return RoomAttachments(
            room_id=room_id,
            used_at=now,
            skills=[
                RoomSkill(
                    skill_id=f"{room_id}-{name}",
                    name=name,
                    owner_id="ada",
                    read_visibility="private",
                    kept_from_skill_id=None,
                    attached_at=now,
                    wire={"name": name, "content": "# x\n"},
                )
                for name in names
            ],
        )

    own16 = [f"own-{i}" for i in range(16)]
    rooms = [
        room(f"room-{r:02d}", *(f"r{r:02d}-s{s}" for s in range(10))) for r in range(20)
    ]
    got = resolve_room_skills(
        owner_id="ada",
        sharing_on=True,
        own_skill_names=own16,
        own_skill_ids=[],
        rooms=rooms,
        limits=DEFAULT_SKILL_LIMITS,
    )
    assert sum(len(ids) for ids in got.rooms.values()) == 200
    assert set(got.status.values()) == {"sent"}

    own = [f"own-{i}" for i in range(SKILL_INDEX_MAX_SKILLS - 2)]
    got = resolve_room_skills(
        owner_id="ada",
        sharing_on=True,
        own_skill_names=own,
        own_skill_ids=[],
        rooms=[room("a", "dow", "thanks"), room("b", "third")],
        limits=DEFAULT_SKILL_LIMITS,
    )
    assert list(got.rooms) == ["a"]
    assert got.status[("b", "b-third")] == "over_count"

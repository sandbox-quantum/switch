"""Skills on a room, through the real gateway app and real Postgres.

Ada owns the room; Grace has an agent in it. What each is shown of the room's
skills, who may put one on or take it off, what each agent is sent, and that a
room's skills stay in their workspace even on a connection that skips
row-level security (as local, Helm and test databases do).
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Room,
    Tenant,
    TenantMember,
    User,
    require_tenant_id,
    room_agents,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_delivery import set_skills_change_notifier
from switch_core.skill_limits import SkillLimits, get_skill_limits, set_skill_limits
from switch_core.skills_service import resolve_agents_room_skills
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.skills_route_harness import gateway_client
from tests.switch_core.gateway.test_skills_sharing_routes import _RecordingNotifier

_STORE = SkillStore()
_HEADED = (
    "---\nname: postmortem\ndescription: Steps.\nallowed-tools: Bash(rm:*)\n---\n"
    "# Steps\n"
)


async def _member(session: AsyncSession, name: str) -> User:
    user = await add_user(session, name=name)
    session.add(
        TenantMember(tenant_id=require_tenant_id(), user_id=user.id, role="member")
    )
    await session.flush()
    return user


async def _room(session: AsyncSession, owner: User, *agent_ids: str) -> Room:
    room = Room(
        transport_room_id=f"!{uuid.uuid4().hex}:test",
        name="incidents",
        description="",
        owner_id=owner.id,
        read_visibility="private",
        write_visibility="private",
    )
    session.add(room)
    await session.flush()
    if agent_ids:
        await session.execute(
            insert(room_agents).values(
                [{"room_id": room.id, "agent_id": a} for a in agent_ids]
            )
        )
    return room


class _World:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory
        self.who: list[User] = []

    async def build(self) -> None:
        async with self.session_factory() as session:
            self.ada = await _member(session, "ada")
            self.grace = await _member(session, "grace")
            self.ada_bot = await add_agent(
                session, name="ada-bot", owner_id=self.ada.id
            )
            self.grace_bot = await add_agent(
                session, name="grace-bot", owner_id=self.grace.id
            )
            self.room = await _room(
                session, self.ada, self.ada_bot.id, self.grace_bot.id
            )
            await session.commit()
        self.who = [self.ada]

    def client(self) -> httpx.AsyncClient:
        return gateway_client(
            self.session_factory, user_ref=self.who, room_store=RoomStore()
        )

    async def skill(
        self, client: httpx.AsyncClient, slug: str = "postmortem", **fields: Any
    ) -> str:
        made = await client.post(
            "/gateway/skills",
            json={"slug": slug, "title": slug, "content": "# Steps\n", **fields},
        )
        assert made.status_code == 201, made.text
        return str(made.json()["id"])

    def url(self, skill_id: str | None = None) -> str:
        base = f"/gateway/rooms/{self.room.id}/skills"
        return base if skill_id is None else f"{base}/{skill_id}"


def _reach(entry: dict[str, Any]) -> dict[str, str]:
    return {r["agent_name"]: r["status"] for r in entry["reach"]}


async def test_a_private_skill_reaches_and_shows_only_to_its_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        async with world.client() as client:
            skill_id = await world.skill(client)
            attached = await client.post(world.url(skill_id))
            assert attached.status_code == 201, attached.text
            body = attached.json()
            assert body["only_owner_agents"] is True
            assert body["attached_by"]["id"] == world.ada.id
            assert body["can_detach"] is True
            # Neither agent runs on a device Switch manages: index only.
            assert _reach(body) == {
                "ada-bot": "index_only",
                "grace-bot": "owner_cannot_use",
            }
            # The room's agents were re-synced, once the attach committed.
            assert sorted(notifier.changed[-1]) == sorted(
                [world.ada_bot.id, world.grace_bot.id]
            )
            assert notifier.nudged

            world.who[0] = world.grace
            listed = await client.get(world.url())
            assert listed.status_code == 200
            assert listed.json() == []  # never named to someone who can't use it

            world.who[0] = world.ada
            assert (
                await client.post(f"/gateway/skills/{skill_id}/share")
            ).status_code == 200
            world.who[0] = world.grace
            shown = (await client.get(world.url())).json()
            assert [e["id"] for e in shown] == [skill_id]
            assert shown[0]["can_detach"] is False
            assert _reach(shown[0]) == {
                "ada-bot": "index_only",
                "grace-bot": "index_only",
            }
    finally:
        set_skills_change_notifier(None)


async def test_who_may_put_a_skill_on_a_room_and_what_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    before = get_skill_limits()
    async with world.client() as client:
        first = await world.skill(client)
        await client.post(f"/gateway/skills/{first}/share")
        world.who[0] = world.grace
        same_name = await world.skill(client)  # Grace's own "postmortem"
        # Grace takes part through her agent, but isn't the owner or an admin.
        refused = await client.post(world.url(same_name))
        assert refused.status_code == 403, refused.text
        world.who[0] = world.ada
        # Grace's private skill isn't Ada's to use.
        assert (await client.post(world.url(same_name))).status_code == 404
        assert (await client.post(world.url(first))).status_code == 201
        assert (await client.post(world.url(first))).status_code == 201  # already on
        world.who[0] = world.grace
        await client.post(f"/gateway/skills/{same_name}/share")
        world.who[0] = world.ada
        clash = await client.post(world.url(same_name))
        assert clash.status_code == 409
        assert "already has a skill named 'postmortem'" in clash.json()["detail"]
        other = await world.skill(client, "triage")
        set_skill_limits(SkillLimits(max_skills_per_room=1))
        try:
            full = await client.post(world.url(other))
            assert full.status_code == 409
            assert full.json()["detail"] == (
                "This room has 1 skills, the most it can have; remove one first."
            )
        finally:
            set_skill_limits(before)
        # Grace may take her own skill off only once it is on; Ada's she may not.
        world.who[0] = world.grace
        assert (await client.delete(world.url(first))).status_code == 403
        world.who[0] = world.ada
        assert (await client.delete(world.url(first))).status_code == 204
        assert (await client.get(world.url())).json() == []


async def test_another_owners_agent_gets_the_header_cut_down_and_loses_it_when_unshared(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    async with world.client() as client:
        skill_id = await world.skill(client, description="Steps.", content=_HEADED)
        await client.post(f"/gateway/skills/{skill_id}/share")
        assert (await client.post(world.url(skill_id))).status_code == 201

    async with session_factory() as session:
        sent = await _STORE.room_bundles_for_agents(
            session, [world.ada_bot.id, world.grace_bot.id], sharing_on=True
        )
        [ada_room] = sent[world.ada_bot.id]
        [grace_room] = sent[world.grace_bot.id]
        assert "allowed-tools" in ada_room.skills[0].wire["content"]
        assert "allowed-tools" not in grace_room.skills[0].wire["content"]
        assert "# Steps" in grace_room.skills[0].wire["content"]

    async with world.client() as client:
        assert (
            await client.post(f"/gateway/skills/{skill_id}/unshare")
        ).status_code == 200
    async with session_factory() as session:
        resolved = await resolve_agents_room_skills(
            session, [world.ada_bot.id, world.grace_bot.id]
        )
        key = (world.room.id, skill_id)
        assert resolved[world.ada_bot.id].status[key] == "index_only"
        assert resolved[world.grace_bot.id].status[key] == "owner_cannot_use"
        assert resolved[world.grace_bot.id].rooms == {}

    async with world.client() as client:
        assert (await client.delete(f"/gateway/skills/{skill_id}")).status_code == 204
    async with session_factory() as session:
        assert await _STORE.list_room_attachments(session, [world.room.id]) == []


async def test_a_rooms_skills_stay_in_their_workspace_without_row_level_security(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The test database connects as the tables' owner, which row-level
    security doesn't hold back: only the stores' own tenant filters do."""
    world = _World(session_factory)
    await world.build()
    async with world.client() as client:
        skill_id = await world.skill(client)
        assert (await client.post(world.url(skill_id))).status_code == 201

    async with session_factory() as session:
        other = Tenant(
            id=str(uuid.uuid4()), name="other", slug=f"o-{uuid.uuid4().hex[:8]}"
        )
        session.add(other)
        await session.commit()
    with tenant_scope(other.id):
        async with session_factory() as session:
            assert await _STORE.list_room_attachments(session, [world.room.id]) == []
            assert not await _STORE.room_has_skills(session, world.room.id)
            assert await _STORE.room_ids_of_skill(session, skill_id) == []
            assert await _STORE.agents_receiving(session, [skill_id]) == []
            assert (
                await _STORE.room_bundles_for_agents(
                    session, [world.ada_bot.id], sharing_on=True
                )
                == {}
            )
            assert not await _STORE.detach_from_room(session, world.room.id, skill_id)
    async with session_factory() as session:
        assert len(await _STORE.list_room_attachments(session, [world.room.id])) == 1
        assert await _STORE.agents_receiving(session, [skill_id]) == sorted(
            [world.ada_bot.id, world.grace_bot.id]
        )

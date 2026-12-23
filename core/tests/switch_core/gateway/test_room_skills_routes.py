"""Skills on a room, through the real gateway app and real Postgres.

Ada owns the room; Grace has an agent in it. What each is shown of the room's
skills, who may put one on or take it off, what each agent is sent, and that a
room's skills stay in their workspace even on a connection that skips
row-level security (as local, Helm and test databases do).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import skills_service
from switch_core.db.models import (
    AgentController,
    AgentDefinition,
    Room,
    RoomAdmin,
    Skill,
    Tenant,
    TenantMember,
    User,
    require_tenant_id,
    room_agents,
)
from switch_core.db.stores import skill_store as skill_store_module
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_delivery import set_skills_change_notifier
from switch_core.skill_limits import (
    DEFAULT_SKILL_LIMITS,
    SkillLimits,
    get_skill_limits,
    set_skill_limits,
)
from switch_core.skills_service import resolve_agents_room_skills
from switch_core.tenant_context import tenant_scope
from tests.switch_core.bridges.agent.test_room_skill_tools import _Admin, _Lifecycle
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.skills_route_harness import gateway_client
from tests.switch_core.gateway.test_skills_sharing_routes import _RecordingNotifier
from tests.switch_core.statement_counts import StatementCounts

_STORE = SkillStore()


@pytest.fixture(autouse=True)
def _devices_report_room_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover what an old device is told, which is on once
    controllers send `skills.rooms` (`DEVICE_UPDATE_HINTS`)."""
    monkeypatch.setattr(skills_service, "DEVICE_UPDATE_HINTS", True)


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


def _reach(entry: dict[str, Any]) -> dict[str, str | None]:
    return {r["agent_name"]: r["status"] for r in entry["reach"]}


def _seen(entry: dict[str, Any], agent: str) -> dict[str, Any]:
    """All the viewer is told of one agent in the room for this skill."""
    [found] = [r for r in entry["reach"] if r["agent_name"] == agent]
    return {
        "status": found["status"],
        "device_needs_update": found["device_needs_update"],
    }


# What anyone but its owner is told of Grace's agent on an old device: that it
# is in the room, and that its device needs an update. Never whether it gets
# a skill, or why not.
_GRACES_AGENT_TO_OTHERS = {"status": None, "device_needs_update": True}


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
            # Ada's agent runs on no device Switch manages: index only. Grace's
            # is someone else's: Ada is told only that it is in the room.
            assert _reach(body) == {"ada-bot": "index_only", "grace-bot": None}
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
            assert _reach(shown[0]) == {"ada-bot": None, "grace-bot": "index_only"}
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


async def _make_admin(
    session_factory: async_sessionmaker[AsyncSession], room: Room, user: User, by: User
) -> None:
    async with session_factory() as session:
        session.add(RoomAdmin(room_id=room.id, user_id=user.id, granted_by=by.id))
        await session.commit()


async def test_a_private_skill_someone_else_cant_see_doesnt_block_their_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    await _make_admin(session_factory, world.room, world.grace, world.ada)
    async with world.client() as client:
        adas = await world.skill(client)  # private "postmortem"
        assert (await client.post(world.url(adas))).status_code == 201
        world.who[0] = world.grace
        graces = await world.skill(client)  # her own "postmortem"
        attached = await client.post(world.url(graces))
        assert attached.status_code == 201, attached.text
        listed = (await client.get(world.url())).json()
        assert [e["id"] for e in listed] == [graces]  # Ada's still unnamed to her
    async with session_factory() as session:
        resolved = await resolve_agents_room_skills(
            session, [world.ada_bot.id, world.grace_bot.id]
        )
    assert resolved[world.ada_bot.id].rooms == {world.room.id: [adas]}
    assert resolved[world.grace_bot.id].rooms == {world.room.id: [graces]}


async def test_only_owner_agents_follows_the_sharing_switch(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    async with world.client() as client:
        private = await world.skill(client, "triage")
        shared = await world.skill(client)
        await client.post(f"/gateway/skills/{shared}/share")
        for skill_id in (private, shared):
            assert (await client.post(world.url(skill_id))).status_code == 201
        flags = {
            e["name"]: e["only_owner_agents"]
            for e in (await client.get(world.url())).json()
        }
        assert flags == {"triage": True, "postmortem": False}
        async with session_factory() as session:
            await _STORE.set_sharing_on(session, False)
            await session.commit()
        flags = {
            e["name"]: e["only_owner_agents"]
            for e in (await client.get(world.url())).json()
        }
        assert flags == {"triage": True, "postmortem": True}


async def test_the_agents_room_skills_page_for_its_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    async with session_factory() as session:
        older = await session.get(Room, world.room.id)
        assert older is not None
        older.created_at = datetime(2026, 1, 1, tzinfo=UTC)
        newer = await _room(session, world.ada, world.ada_bot.id, world.grace_bot.id)
        newer_id = newer.id
        await session.commit()
    async with world.client() as client:
        own = await world.skill(client, "notes")
        await client.post(f"/gateway/agents/{world.ada_bot.id}/skills/{own}")
        shared = await world.skill(client)
        await client.post(f"/gateway/skills/{shared}/share")
        assert (
            await client.post(f"/gateway/rooms/{newer_id}/skills/{shared}")
        ).status_code == 201
        assert (await client.post(world.url(own))).status_code == 201
        world.who[0] = world.grace
        graces = await world.skill(client, "triage")  # private, Grace's
        world.who[0] = world.ada
        await _make_admin(session_factory, world.room, world.grace, world.ada)
        world.who[0] = world.grace
        assert (await client.post(world.url(graces))).status_code == 201

        world.who[0] = world.ada
        page = await client.get(f"/gateway/agents/{world.ada_bot.id}/room-skills")
        assert page.status_code == 200, page.text
        assert [
            (r["room_id"], [(s["name"], s["status"]) for s in r["skills"]])
            for r in page.json()
        ] == [
            # Most recently used first: neither has been connected to, so the
            # newer room leads.
            (newer_id, [("postmortem", "index_only")]),
            (
                world.room.id,
                [("notes", "own_skill_same_name")],
            ),  # Grace's private one left out
        ]
        assert page.json()[0]["skills"][0]["owner"]["id"] == world.ada.id
        assert page.json()[0]["skills"][0]["shared"] is True
        world.who[0] = world.grace
        refused = await client.get(f"/gateway/agents/{world.ada_bot.id}/room-skills")
        assert refused.status_code == 403


async def test_a_skills_rooms_on_its_page_and_who_may_take_one_off(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    async with session_factory() as session:
        hidden = await _room(session, world.ada, world.ada_bot.id)  # no Grace in it
        hidden_id = hidden.id
        await session.commit()
    async with world.client() as client:
        world.who[0] = world.grace
        graces = await world.skill(client)
        await client.post(f"/gateway/skills/{graces}/share")
        world.who[0] = world.ada
        for room_id in (world.room.id, hidden_id):
            assert (
                await client.post(f"/gateway/rooms/{room_id}/skills/{graces}")
            ).status_code == 201

        world.who[0] = world.grace
        mine = (await client.get(f"/gateway/skills/{graces}")).json()
        assert [r["id"] for r in mine["rooms"]] == [world.room.id]  # the other is Ada's
        assert mine["rooms_count"] == 2
        world.who[0] = world.ada
        theirs = (await client.get(f"/gateway/skills/{graces}")).json()
        assert sorted(r["id"] for r in theirs["rooms"]) == sorted(
            [world.room.id, hidden_id]
        )
        assert theirs["rooms_count"] is None

        # Grace isn't an admin here, but may take her own skill off.
        world.who[0] = world.grace
        assert (await client.delete(world.url(graces))).status_code == 204
        assert (await client.get(world.url())).json() == []


async def test_a_kept_copy_cant_go_on_a_room_nor_be_offered_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    await _make_admin(session_factory, world.room, world.grace, world.ada)
    async with world.client() as client:
        adas = await world.skill(client)
        await client.post(f"/gateway/skills/{adas}/share")
        world.who[0] = world.grace
        await client.post(f"/gateway/agents/{world.grace_bot.id}/skills/{adas}")
        world.who[0] = world.ada
        await client.post(f"/gateway/skills/{adas}/unshare")
        world.who[0] = world.grace
        async with session_factory() as session:
            kept_id = (
                await session.execute(
                    select(Skill.id).where(Skill.kept_from_skill_id == adas)
                )
            ).scalar_one()
        refused = await client.post(world.url(kept_id))
        assert refused.status_code == 409, refused.text
        assert "kept for the agents" in refused.json()["detail"]
        # The skill page's room list refuses it the same way.
        candidates = await client.get(f"/gateway/skills/{kept_id}/room-candidates")
        assert candidates.status_code == 409
        assert candidates.json()["detail"] == refused.json()["detail"]


async def test_a_skill_the_server_cant_load_is_said_to_be_unavailable(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(session_factory)
    await world.build()
    async with world.client() as client:
        broken = await world.skill(client, "broken")
        assert (await client.post(world.url(broken))).status_code == 201
        real = skill_store_module.render_skill_markdown_cached

        def refuse_broken(slug: str, description: str, content: str) -> str:
            if slug == "broken":
                raise ValueError("cannot render")
            return real(slug, description, content)

        monkeypatch.setattr(
            skill_store_module, "render_skill_markdown_cached", refuse_broken
        )
        listed = (await client.get(world.url())).json()
        assert _reach(listed[0])["ada-bot"] == "skill_unavailable"
        page = (
            await client.get(f"/gateway/agents/{world.ada_bot.id}/room-skills")
        ).json()
        assert page[0]["skills"][0]["status"] == "skill_unavailable"


async def test_a_person_putting_a_skill_on_tells_the_room_without_naming_a_private_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    admin = _Admin()
    async with gateway_client(
        session_factory,
        user_ref=world.who,
        room_store=RoomStore(),
        client_lifecycle=_Lifecycle(admin),
    ) as client:
        shared = await world.skill(client, title="Release checklist")
        await client.post(f"/gateway/skills/{shared}/share")
        private = await world.skill(client, "secret-plan")
        assert (await client.post(world.url(shared))).status_code == 201
        assert (await client.post(world.url(private))).status_code == 201
        assert (await client.post(world.url(private))).status_code == 201  # on already
        assert (await client.delete(world.url(private))).status_code == 204
    room = world.room.transport_room_id
    assert admin.sent == [
        (
            room,
            "🧩 ada added skill “Release checklist” to this room; agents here get it.",
        ),
        (room, "🧩 ada added a private skill for their own agents."),
        (room, "🧩 ada removed a private skill for their own agents."),
    ]


async def test_with_sharing_off_a_shared_skill_is_told_unnamed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    await _make_admin(session_factory, world.room, world.grace, world.ada)
    admin = _Admin()
    async with gateway_client(
        session_factory,
        user_ref=world.who,
        room_store=RoomStore(),
        client_lifecycle=_Lifecycle(admin),
    ) as client:
        shared = await world.skill(client, title="Release checklist")
        await client.post(f"/gateway/skills/{shared}/share")
        private = await world.skill(client, "secret-plan")
        assert (await client.post(world.url(private))).status_code == 201
        async with session_factory() as session:
            await _STORE.set_sharing_on(session, False)
            await session.commit()
        assert (await client.post(world.url(shared))).status_code == 201
        assert (await client.delete(world.url(shared))).status_code == 204
        # A room admin can't take off a skill they can't see, nor learn from
        # the answer or the room whether it was there: the same 204 as for
        # one that isn't on the room, nothing changed, nothing told.
        world.who[0] = world.grace
        assert (await client.delete(world.url(private))).status_code == 204
        # And for another private skill of Ada's that isn't on the room.
        world.who[0] = world.ada
        absent = await world.skill(client, "nowhere")
        world.who[0] = world.grace
        assert (await client.delete(world.url(absent))).status_code == 204
        async with session_factory() as session:
            on_room = await _STORE.list_room_attachments(session, [world.room.id])
        assert private in {a.skill.id for a in on_room}
    assert [body for _, body in admin.sent] == [
        "🧩 ada added a private skill for their own agents.",
        "🧩 ada added a private skill for their own agents.",
        "🧩 ada removed a private skill for their own agents.",
    ]


async def _on_an_old_device(
    session_factory: async_sessionmaker[AsyncSession], agent_id: str, owner: User
) -> None:
    """The agent runs on a machine of its owner's that doesn't take room skills."""
    async with session_factory() as session:
        controller = AgentController(
            owner_id=owner.id, name="old", kind="console", features=["skills.isolated"]
        )
        session.add(controller)
        await session.flush()
        session.add(
            AgentDefinition(
                agent_id=agent_id,
                owner_id=owner.id,
                controller_id=controller.id,
                revision=1,
                desired_state="running",
                definition={"provider": "claude", "instructions": "Hi"},
            )
        )
        await session.commit()


async def test_a_skill_hidden_from_the_viewer_never_changes_what_they_see_of_another_agent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """fable's probe: Grace's private acme-merger is on the room first; Ada
    puts her own shared acme-merger on, and a control skill. Grace's agent
    must look the same for both, in the attach answer and the list."""
    world = _World(session_factory)
    await world.build()
    await _on_an_old_device(session_factory, world.grace_bot.id, world.grace)
    async with world.client() as client:
        world.who[0] = world.grace
        hidden = await world.skill(client, "acme-merger")
        async with session_factory() as session:
            await _STORE.attach_to_room(session, world.room.id, hidden, world.grace.id)
            await session.commit()
        world.who[0] = world.ada
        probe = await world.skill(client, "acme-merger")
        control = await world.skill(client, "control")
        for skill_id in (probe, control):
            await client.post(f"/gateway/skills/{skill_id}/share")
        answers = [
            (await client.post(world.url(skill_id))).json()
            for skill_id in (probe, control)
        ]
        assert (
            _seen(answers[0], "grace-bot")
            == _seen(answers[1], "grace-bot")
            == _GRACES_AGENT_TO_OTHERS
        )
        listed = {e["id"]: e for e in (await client.get(world.url())).json()}
        assert hidden not in listed
        assert (
            _seen(listed[probe], "grace-bot")
            == _seen(listed[control], "grace-bot")
            == _GRACES_AGENT_TO_OTHERS
        )
        # Grace, who owns the agent, sees why.
        world.who[0] = world.grace
        mine = {e["id"]: e for e in (await client.get(world.url())).json()}
        assert _reach(mine[probe])["grace-bot"] == "room_skill_same_name"


async def test_an_agents_own_skill_of_the_name_is_never_given_away(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    await _on_an_old_device(session_factory, world.grace_bot.id, world.grace)
    async with world.client() as client:
        world.who[0] = world.grace
        own = await world.skill(client, "acme-merger")
        await client.post(f"/gateway/agents/{world.grace_bot.id}/skills/{own}")
        world.who[0] = world.ada
        probe = await world.skill(client, "acme-merger")
        control = await world.skill(client, "control")
        for skill_id in (probe, control):
            await client.post(f"/gateway/skills/{skill_id}/share")
            assert (await client.post(world.url(skill_id))).status_code == 201
        listed = {e["id"]: e for e in (await client.get(world.url())).json()}
        assert (
            _seen(listed[probe], "grace-bot")
            == _seen(listed[control], "grace-bot")
            == _GRACES_AGENT_TO_OTHERS
        )
        world.who[0] = world.grace
        mine = {e["id"]: e for e in (await client.get(world.url())).json()}
        assert _reach(mine[probe])["grace-bot"] == "own_skill_same_name"


async def _what_ada_sees_of_graces_agent(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    hidden: bool,
    graces_agent_has_its_own: bool,
    adas_private_renamed: bool,
) -> dict[str, Any]:
    """A room where Ada puts Bob's shared acme-merger and a control skill on,
    and what she is shown of Grace's agent (on an old device) for each, in
    the attach answers, the room's list and each skill's Rooms tab. `hidden`: Grace's private acme-merger
    is on the room first. `graces_agent_has_its_own`: her agent has one of
    its own attached. `adas_private_renamed`: Ada's own private skill, on
    the room before the others, is renamed acme-merger afterwards."""
    world = _World(session_factory)
    await world.build()
    async with session_factory() as session:
        bob = await _member(session, "bob")
        await session.commit()
    await _on_an_old_device(session_factory, world.grace_bot.id, world.grace)
    async with world.client() as client:
        adas = None
        if adas_private_renamed:
            adas = await world.skill(client, "x")
            assert (await client.post(world.url(adas))).status_code == 201
        world.who[0] = world.grace
        graces = None
        if graces_agent_has_its_own or hidden:
            graces = await world.skill(client, "acme-merger")
        if graces_agent_has_its_own:
            await client.post(f"/gateway/agents/{world.grace_bot.id}/skills/{graces}")
        if hidden:
            assert graces is not None
            async with session_factory() as session:
                await _STORE.attach_to_room(
                    session, world.room.id, graces, world.grace.id
                )
                await session.commit()
        world.who[0] = bob
        probe = await world.skill(client, "acme-merger")
        await client.post(f"/gateway/skills/{probe}/share")
        world.who[0] = world.ada
        control = await world.skill(client, "control")
        await client.post(f"/gateway/skills/{control}/share")
        answers = [
            _seen((await client.post(world.url(s))).json(), "grace-bot")
            for s in (probe, control)
        ]
        if adas is not None:
            renamed = await client.patch(
                f"/gateway/skills/{adas}", json={"slug": "acme-merger"}
            )
            assert renamed.status_code == 200, renamed.text
        listed = {e["id"]: e for e in (await client.get(world.url())).json()}
        rooms_tab = [
            (await client.get(f"/gateway/skills/{s}")).json()["rooms"]
            for s in (probe, control)
        ]
        return {
            "answers": answers,
            "probe": _seen(listed[probe], "grace-bot"),
            "control": _seen(listed[control], "grace-bot"),
            "rooms_tab": [[r["needs_update"] for r in rooms] for rooms in rooms_tab],
        }


@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "not-hidden"])
@pytest.mark.parametrize(
    ("graces_agent_has_its_own", "adas_private_renamed"),
    [(False, True), (True, False), (False, False), (True, True)],
    ids=["readable-same-name-that-blocks-nobody", "own", "plain", "both"],
)
async def test_a_hidden_skill_changes_nothing_ada_sees_of_graces_agent(
    session_factory: async_sessionmaker[AsyncSession],
    hidden: bool,
    graces_agent_has_its_own: bool,
    adas_private_renamed: bool,
) -> None:
    """fable's probes: with and without Grace's hidden acme-merger on the
    room (and her agent's own), Ada is shown the same of Grace's agent, for
    the probe as for the control: that it is in the room, on an old device."""
    seen = await _what_ada_sees_of_graces_agent(
        session_factory,
        hidden=hidden,
        graces_agent_has_its_own=graces_agent_has_its_own,
        adas_private_renamed=adas_private_renamed,
    )
    assert seen == {
        "answers": [_GRACES_AGENT_TO_OTHERS, _GRACES_AGENT_TO_OTHERS],
        "probe": _GRACES_AGENT_TO_OTHERS,
        "control": _GRACES_AGENT_TO_OTHERS,
        # One room each, flagged for Grace's agent's device, whatever it gets.
        "rooms_tab": [[True], [True]],
    }


@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "not-hidden"])
async def test_the_counts_test_no_name_through_another_persons_agent(
    session_factory: async_sessionmaker[AsyncSession], hidden: bool
) -> None:
    """fable's count probe: Grace's agent may have one room skill. Whether
    Grace's own room holds a private skill of hers decides whether it gets
    Ada's here; Ada is shown the same either way."""
    world = _World(session_factory)
    await world.build()
    async with session_factory() as session:
        graces_room = await _room(session, world.grace, world.grace_bot.id)
        graces_room.created_at = datetime.now(UTC) + timedelta(days=1)
        graces_room_id = graces_room.id
        await session.commit()
    set_skill_limits(SkillLimits(max_room_skills_per_agent=1))
    try:
        async with world.client() as client:
            if hidden:
                world.who[0] = world.grace
                graces = await world.skill(client, "secret")
                async with session_factory() as session:
                    await _STORE.attach_to_room(
                        session, graces_room_id, graces, world.grace.id
                    )
                    await session.commit()
                world.who[0] = world.ada
            probe = await world.skill(client, "probe")
            await client.post(f"/gateway/skills/{probe}/share")
            answer = (await client.post(world.url(probe))).json()
            listed = (await client.get(world.url())).json()
        assert (
            _seen(answer, "grace-bot")
            == _seen(listed[0], "grace-bot")
            == {
                "status": None,
                "device_needs_update": False,
            }
        )
    finally:
        set_skill_limits(DEFAULT_SKILL_LIMITS)


async def test_no_answer_to_anyone_else_says_whether_an_agent_gets_a_skill(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The room's list and the attach answer, for every viewer: a status only
    for the viewer's own agents."""
    world = _World(session_factory)
    await world.build()
    await _make_admin(session_factory, world.room, world.grace, world.ada)
    async with world.client() as client:
        answers: list[tuple[User, dict[str, Any]]] = []
        for who, slug in ((world.ada, "adas"), (world.grace, "graces")):
            world.who[0] = who
            skill_id = await world.skill(client, slug)
            await client.post(f"/gateway/skills/{skill_id}/share")
            answers.append((who, (await client.post(world.url(skill_id))).json()))
            answers.extend(
                (who, entry) for entry in (await client.get(world.url())).json()
            )
    owners = {world.ada_bot.id: world.ada.id, world.grace_bot.id: world.grace.id}
    for viewer, entry in answers:
        for reach in entry["reach"]:
            if owners[reach["agent_id"]] == viewer.id:
                assert reach["status"] is not None
            else:
                assert reach["status"] is None, (viewer.name, reach)


async def test_a_skills_page_lists_its_rooms_and_where_it_may_still_go(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    async with session_factory() as session:
        spare = await _room(session, world.ada)  # Ada's, no agents yet
        spare_id = spare.id
        gone = await _room(session, world.ada)
        gone.archived_at = datetime.now(UTC)
        frozen = await _room(session, world.ada)
        frozen.frozen_at = datetime.now(UTC)
        await session.commit()
    async with world.client() as client:
        alpha = await world.skill(client)
        await client.post(f"/gateway/skills/{alpha}/share")
        assert (await client.post(world.url(alpha))).status_code == 201
        world.who[0] = world.grace
        graces = await world.skill(client)  # Grace's private "postmortem"
        world.who[0] = world.ada
        # Grace's private skill of the same name on Ada's spare room, put there
        # by the store: Ada can't see it, so it is no same name for her.
        async with session_factory() as session:
            await _STORE.attach_to_room(session, spare_id, graces, world.grace.id)
            await session.commit()

        detail = (await client.get(f"/gateway/skills/{alpha}")).json()
        assert detail["rooms"] == [
            {
                "id": world.room.id,
                "name": "incidents",
                "bridge": None,
                "agents_count": 2,
                "can_detach": True,
                "needs_update": False,
            }
        ]
        candidates = (
            await client.get(f"/gateway/skills/{alpha}/room-candidates")
        ).json()
        by_id = {c["id"]: c for c in candidates}
        assert set(by_id) == {world.room.id, spare_id}  # never archived or frozen
        assert by_id[world.room.id]["already_attached"] is True
        assert by_id[spare_id] == {
            "id": spare_id,
            "name": "incidents",
            "bridge": None,
            "already_attached": False,
            "has_same_slug": False,
            "at_skill_limit": False,
        }
        set_skill_limits(SkillLimits(max_skills_per_room=1))
        try:
            limited = (
                await client.get(f"/gateway/skills/{alpha}/room-candidates")
            ).json()
            # Every skill counts toward the limit, Grace's hidden one too: the
            # attach would be refused there as well.
            assert {c["id"]: c["at_skill_limit"] for c in limited} == {
                world.room.id: True,
                spare_id: True,
            }
            assert {c["id"]: c["has_same_slug"] for c in limited} == {
                world.room.id: False,
                spare_id: False,
            }
        finally:
            set_skill_limits(DEFAULT_SKILL_LIMITS)
        # Grace may put skills on no room here: none are candidates for her.
        world.who[0] = world.grace
        assert (
            await client.get(f"/gateway/skills/{graces}/room-candidates")
        ).json() == []


async def test_an_archived_rooms_skills_dont_change(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = _World(session_factory)
    await world.build()
    async with world.client() as client:
        on = await world.skill(client, "on")
        assert (await client.post(world.url(on))).status_code == 201
        off = await world.skill(client, "off")
        async with session_factory() as session:
            room = await session.get(Room, world.room.id)
            assert room is not None
            room.archived_at = datetime.now(UTC)
            await session.commit()
        for answer in (
            await client.post(world.url(off)),
            await client.delete(world.url(on)),
            await client.delete(world.url(off)),  # not on it: refused all the same
        ):
            assert answer.status_code == 409
            assert "is archived" in answer.json()["detail"]
        listed = (await client.get(world.url())).json()
        rooms = (await client.get(f"/gateway/skills/{on}")).json()["rooms"]
    assert [entry["id"] for entry in listed] == [on]
    # Nobody is offered a removal the room would refuse.
    assert [entry["can_detach"] for entry in listed] == [False]
    assert [room["can_detach"] for room in rooms] == [False]


async def test_a_skills_rooms_show_an_old_device_by_that_device_alone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """In an archived room, which gives no agent anything, Grace's agent on
    an old device is still flagged; for Ada's private skill, which never
    reaches Grace's agent, it isn't."""
    world = _World(session_factory)
    await world.build()
    await _on_an_old_device(session_factory, world.grace_bot.id, world.grace)
    async with world.client() as client:
        shared = await world.skill(client, "shared-one")
        await client.post(f"/gateway/skills/{shared}/share")
        private = await world.skill(client, "private-one")
        for skill_id in (shared, private):
            assert (await client.post(world.url(skill_id))).status_code == 201

        async def flags(skill_id: str) -> list[bool]:
            rooms = (await client.get(f"/gateway/skills/{skill_id}")).json()["rooms"]
            return [room["needs_update"] for room in rooms]

        assert await flags(shared) == [True]
        assert await flags(private) == [False]
        async with session_factory() as session:
            room = await session.get(Room, world.room.id)
            assert room is not None
            room.archived_at = datetime.now(UTC)
            await session.commit()
        assert await flags(shared) == [True]
        assert await flags(private) == [False]


async def test_room_candidates_read_the_callers_rooms_in_a_fixed_number_of_statements(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Rooms Ada owns, rooms where she is a room admin, and rooms she is only
    in: the same number of statements for one of each as for three."""
    world = _World(session_factory)
    await world.build()
    counts = StatementCounts(session_factory.kw["bind"])

    async def add_rooms() -> tuple[str, str, str]:
        async with session_factory() as session:
            owned = await _room(session, world.ada, world.ada_bot.id)
            admin = await _room(session, world.grace, world.ada_bot.id)
            member = await _room(session, world.grace, world.ada_bot.id)
            await session.commit()
        await _make_admin(session_factory, admin, world.ada, world.grace)
        return owned.id, admin.id, member.id

    try:
        async with world.client() as client:
            skill = await world.skill(client, "probe")
            url = f"/gateway/skills/{skill}/room-candidates"
            seen: list[set[str]] = []
            made: list[tuple[str, str, str]] = []
            sizes: list[int] = []
            for _ in range(3):
                made.append(await add_rooms())
                with counts.scope("candidates") as scope:
                    answer = (await client.get(url)).json()
                sizes.append(scope.count)
                seen.append({room["id"] for room in answer})
        everything = {room for rooms in made for room in rooms}
        owned_or_admin = {room for rooms in made for room in rooms[:2]}
        assert seen[-1] == owned_or_admin | {world.room.id}
        assert not (seen[-1] & (everything - owned_or_admin))
        assert sizes[0] == sizes[1] == sizes[2], sizes
    finally:
        counts.close()


async def test_a_skill_whose_owner_left_is_by_a_former_member(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """On the room's list and on the agent's page, as the Library says it."""
    world = _World(session_factory)
    await world.build()
    await _make_admin(session_factory, world.room, world.grace, world.ada)
    async with world.client() as client:
        world.who[0] = world.grace
        graces = await world.skill(client, "graces")
        await client.post(f"/gateway/skills/{graces}/share")
        assert (await client.post(world.url(graces))).status_code == 201
        world.who[0] = world.ada

        async def shown() -> tuple[dict[str, Any], dict[str, Any]]:
            [entry] = (await client.get(world.url())).json()
            [room] = (
                await client.get(f"/gateway/agents/{world.ada_bot.id}/room-skills")
            ).json()
            return entry, room["skills"][0]

        entry, on_agent = await shown()
        assert entry["owner"]["name"] == on_agent["owner"]["name"] == "grace"
        async with session_factory() as session:
            await session.execute(
                delete(TenantMember).where(TenantMember.user_id == world.grace.id)
            )
            await session.commit()
        entry, on_agent = await shown()
    assert entry["owner"]["name"] == "a former member"
    assert entry["attached_by"]["name"] == "a former member"
    assert on_agent["owner"]["name"] == "a former member"


async def test_making_private_or_deleting_a_skill_tells_its_rooms(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Named where it was named before; a private skill deleted, unnamed."""
    world = _World(session_factory)
    await world.build()
    admin = _Admin()
    async with gateway_client(
        session_factory,
        user_ref=world.who,
        room_store=RoomStore(),
        client_lifecycle=_Lifecycle(admin),
    ) as client:
        shared = await world.skill(client, title="Release checklist")
        await client.post(f"/gateway/skills/{shared}/share")
        gone = await world.skill(client, "runbook", title="Runbook")
        await client.post(f"/gateway/skills/{gone}/share")
        private = await world.skill(client, "secret-plan")
        for skill_id in (shared, gone, private):
            assert (await client.post(world.url(skill_id))).status_code == 201
        admin.sent.clear()
        assert (
            await client.post(f"/gateway/skills/{shared}/unshare")
        ).status_code == 200
        assert (await client.delete(f"/gateway/skills/{gone}")).status_code == 204
        assert (await client.delete(f"/gateway/skills/{private}")).status_code == 204
    room = world.room.transport_room_id
    assert admin.sent == [
        (
            room,
            "🧩 ada made “Release checklist” private; only ada's agents get it now.",
        ),
        (room, "🧩 “Runbook” was deleted; agents here no longer get it."),
        (room, "🧩 a private skill was removed."),
    ]


async def test_a_rooms_skills_list_reads_only_what_its_viewer_is_told(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grace's agent is in Ada's room and in a room of Grace's own with a
    skill on it. Ada's view of her room says nothing of Grace's agent beyond
    that it is there, so nothing of Grace's other room is read for it; and an
    archived room's list reads nothing at all."""
    from switch_core.db.stores import skill_store as skill_store_module

    world = _World(session_factory)
    await world.build()
    decoded: list[str] = []
    real = skill_store_module._decode_bundle

    def counting(skill: Any, *args: Any, **kwargs: Any) -> Any:
        decoded.append(skill.slug)
        return real(skill, *args, **kwargs)

    async with world.client() as client:
        world.who[0] = world.grace
        graces = await world.skill(client, "graces-own")
        async with session_factory() as session:
            other = await _room(session, world.grace, world.grace_bot.id)
            await _STORE.attach_to_room(session, other.id, graces, world.grace.id)
            await session.commit()
        world.who[0] = world.ada
        adas = await world.skill(client, "adas")
        assert (await client.post(world.url(adas))).status_code == 201
        monkeypatch.setattr(skill_store_module, "_decode_bundle", counting)
        listed = await client.get(world.url())
        assert listed.status_code == 200
        assert "graces-own" not in decoded
        assert set(decoded) <= {"adas"}
        async with session_factory() as session:
            room = await session.get(Room, world.room.id)
            assert room is not None
            room.archived_at = datetime.now(UTC)
            await session.commit()
        decoded.clear()
        assert (await client.get(world.url())).status_code == 200
        assert decoded == []


async def test_a_room_full_of_skills_its_admin_cant_see_says_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Grace, a room admin, can't remove Ada's private skill, nor see it; a
    room it fills tells her that, rather than to remove one from a list that
    shows none."""
    world = _World(session_factory)
    await world.build()
    await _make_admin(session_factory, world.room, world.grace, world.ada)
    before = get_skill_limits()
    async with world.client() as client:
        private = await world.skill(client, "secret-plan")
        assert (await client.post(world.url(private))).status_code == 201
        world.who[0] = world.grace
        graces = await world.skill(client, "triage")
        set_skill_limits(SkillLimits(max_skills_per_room=1))
        try:
            full = await client.post(world.url(graces))
        finally:
            set_skill_limits(before)
    assert full.status_code == 409
    assert full.json()["detail"] == (
        "This room has 1 skills, the most it can have, and some are private "
        "skills only their owners can remove."
    )

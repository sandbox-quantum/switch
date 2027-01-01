"""Skills on rooms: who gets which, and that every change reaches them, on Postgres.

One workspace holds Ada and Grace, each with an agent and a room of their own,
and Dana, who administers the workspace. A second workspace holds Carol, her
agent, her room and a skill on it. People call the gateway's routes through the
assembled app: making skills, putting them on rooms and taking them off,
sharing and unsharing, renaming and deleting them, and the sharing switch.
Agents join and leave rooms through the room store (every way an agent joins
or leaves goes through it). Two agents run on their owners' machines; a third,
which Switch doesn't run, changes owner through the transfer (an agent on a
machine can't be transferred).

The model is small: each skill's owner, name and whether it is shared; which
skills are on which room, in the order they were put there; which agent is in
which room and whose it is; and the sharing switch. It says what each call
answers and, for every agent, what of its rooms' skills it gets: in each room,
the skills its owner may use, first of each name. After every step:

1. what the server resolves for each agent is what the model says, and
   nothing from the second workspace reaches the first, or is read from it;
2. every agent whose rooms' skills changed in that step had its revision
   raised in the step's transaction and its device told once it committed.

The calls are made on a connection row-level security doesn't bind.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, ClassVar

import httpx
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    multiple,
    precondition,
    rule,
)
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from switch_core.accounts.transfer import transfer_ownership
from switch_core.authz import Principal
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentDefinition,
    Room,
    Skill,
    Tenant,
    User,
    room_agents,
    room_user_skills,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.skills_service import (
    resolve_agents_room_skills,
    set_skills_change_notifier,
)
from switch_core.tenant_context import tenant_scope
from tests.conftest import TEST_KEYRING, empty_the_database
from tests.switch_core.bridges.agent.skill_tools_harness import RecordingNotifier
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.skills_route_harness import gateway_client

PEOPLE = ("ada", "grace")
ADMIN = "dana"
NAMES = ("alpha", "beta")
AGENTS = {"ada-bot": "ada", "grace-bot": "grace", "spare-bot": "ada"}
#: Switch runs these on their owners' machines; the spare one it doesn't,
#: which is the only kind that can change owner.
MANAGED = ("ada-bot", "grace-bot")
ROOMS = {"ada-room": "ada", "grace-room": "grace"}

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = (
    "a skill put on a room",
    "an agent sent a room skill another owner shared",
    "a private skill on a room kept from another owner's agent",
    "two skills of one name on a room",
    "an agent joined a room with skills",
    "an agent changed owner",
    "the sharing switch turned off with a shared room skill",
)


@dataclass
class Held:
    owner: str
    name: str
    shared: bool = False


@dataclass
class Model:
    skills: dict[str, Held] = field(default_factory=dict)
    #: Each room's skills, in the order they went on.
    on_room: dict[str, list[str]] = field(default_factory=dict)
    members: dict[str, set[str]] = field(default_factory=dict)
    agent_owner: dict[str, str] = field(default_factory=dict)
    sharing_on: bool = True

    def may_use(self, person: str, skill_id: str) -> bool:
        held = self.skills[skill_id]
        if held.owner == person:
            return True
        return self.sharing_on and held.shared

    def in_room(self, person: str, room: str) -> bool:
        return ROOMS[room] == person or any(
            self.agent_owner[agent] == person for agent in self.members[room]
        )

    def prune(self, rooms: Iterable[str], only: str | None = None) -> None:
        """As `RoomStore.drop_private_skills_of_absent_owners`: off `rooms`,
        each private skill (`only` that one) whose owner takes no part in
        the room."""
        for room in rooms:
            self.on_room[room] = [
                skill_id
                for skill_id in self.on_room[room]
                if (only is not None and skill_id != only)
                or self.skills[skill_id].shared
                or self.in_room(self.skills[skill_id].owner, room)
            ]

    def gets(self, agent: str) -> dict[str, list[str]]:
        """Room by room, the skills the agent gets: its owner may use them,
        and the first of each name wins."""
        owner = self.agent_owner[agent]
        result: dict[str, list[str]] = {}
        for room, skill_ids in self.on_room.items():
            if agent not in self.members[room]:
                continue
            names: set[str] = set()
            for skill_id in skill_ids:
                held = self.skills[skill_id]
                if self.may_use(owner, skill_id) and held.name not in names:
                    names.add(held.name)
                    result.setdefault(room, []).append(skill_id)
        return result


class RoomSkillsMachine(RuleBasedStateMachine):
    url: ClassVar[str]

    made = Bundle("made")

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.engine: AsyncEngine = create_async_engine(self.url)
        self.client: httpx.AsyncClient | None = None
        try:
            self._set_up()
        except BaseException:
            self._release()
            raise

    # ── The world ────────────────────────────────────────────────────────────

    def _set_up(self) -> None:
        self.run(empty_the_database(self.engine))
        self.factory = create_session_factory(self.engine)
        self.users: dict[str, User] = {}
        self.agent_ids: dict[str, str] = {}
        self.room_ids: dict[str, str] = {}
        self.model = Model(
            on_room={room: [] for room in ROOMS},
            members={"ada-room": {"ada-bot"}, "grace-room": {"grace-bot", "spare-bot"}},
            agent_owner=dict(AGENTS),
        )
        self.run(self._seed())
        self.acting: list[User] = [self.users["ada"]]
        self.client = gateway_client(
            self.factory,
            user_ref=self.acting,
            tenant_id_ref=[TENANT_ZERO_ID],
            room_store=RoomStore(),
        )
        self.notifier = RecordingNotifier()
        set_skills_change_notifier(self.notifier)  # type: ignore[arg-type]
        self.names = itertools.count(1)
        self._moved: set[str] = set()
        self.counting = True
        self.reached: Counter[str] = Counter()

    async def _seed(self) -> None:
        with tenant_scope(TENANT_ZERO_ID):
            async with self.factory() as session:
                for person in (*PEOPLE, ADMIN, "carol"):
                    user = User(
                        name=person, email=f"{person}@example.invalid", role="user"
                    )
                    session.add(user)
                    await session.flush()
                    self.users[person] = user
                for person in (*PEOPLE, ADMIN):
                    await UserStore().add_membership(
                        session,
                        tenant_id=TENANT_ZERO_ID,
                        user_id=self.users[person].id,
                        role="admin" if person == ADMIN else "member",
                        organization_role="org_admin" if person == ADMIN else "member",
                    )
                for room, owner in ROOMS.items():
                    made = Room(
                        name=room,
                        description="",
                        transport_room_id=f"!{room}:local",
                        owner_id=self.users[owner].id,
                        read_visibility="private",
                        write_visibility="private",
                    )
                    session.add(made)
                    await session.flush()
                    self.room_ids[room] = made.id
                for agent, owner in AGENTS.items():
                    if agent in MANAGED:
                        await self._managed_agent(session, agent, owner)
                    else:
                        made = await add_agent(
                            session, name=agent, owner_id=self.users[owner].id
                        )
                        self.agent_ids[agent] = made.id
                for room, agents in self.model.members.items():
                    await session.execute(
                        insert(room_agents).values(
                            [
                                {
                                    "room_id": self.room_ids[room],
                                    "agent_id": self.agent_ids[a],
                                }
                                for a in agents
                            ]
                        )
                    )
                await session.commit()
        await self._seed_second_workspace()

    async def _managed_agent(self, session: Any, agent: str, owner: str) -> None:
        made = await add_agent(session, name=agent, owner_id=self.users[owner].id)
        self.agent_ids[agent] = made.id
        controller = AgentController(
            owner_id=self.users[owner].id,
            name=f"{agent}'s machine",
            kind="console",
            features=["skills.isolated"],
        )
        session.add(controller)
        await session.flush()
        session.add(
            AgentDefinition(
                agent_id=made.id,
                owner_id=self.users[owner].id,
                controller_id=controller.id,
                revision=1,
                desired_state="running",
                definition={"provider": "claude", "instructions": "Hi"},
            )
        )
        await session.flush()

    async def _seed_second_workspace(self) -> None:
        """Carol's workspace: her agent in her room, with her skill on it."""
        async with self.factory() as session:
            other = Tenant(slug="second", name="Second")
            session.add(other)
            await session.commit()
            self.second = other.id
        with tenant_scope(self.second):
            async with self.factory() as session:
                carol = self.users["carol"]
                await UserStore().add_membership(
                    session,
                    tenant_id=self.second,
                    user_id=carol.id,
                    role="member",
                    organization_role="member",
                )
                bot = await add_agent(session, name="carol-bot", owner_id=carol.id)
                room = Room(
                    name="carol-room",
                    description="",
                    transport_room_id="!carol-room:local",
                    owner_id=carol.id,
                )
                session.add(room)
                await session.flush()
                await session.execute(
                    insert(room_agents).values(room_id=room.id, agent_id=bot.id)
                )
                skill = (
                    await SkillStore().create_with_files(
                        session,
                        Skill(owner_id=carol.id, slug="alpha", title="alpha"),
                        content="# Carol's\n",
                    )
                ).skill
                await SkillStore().set_read_visibility(session, skill, "public")
                await session.execute(
                    insert(room_user_skills).values(
                        room_id=room.id, skill_id=skill.id, attached_by=carol.id
                    )
                )
                await session.commit()
                self.carol_bot, self.carol_room, self.carol_skill = (
                    bot.id,
                    room.id,
                    skill.id,
                )

    def run(self, coroutine: Any) -> Any:
        return self.loop.run_until_complete(coroutine)

    def teardown(self) -> None:
        self._release()

    def _release(self) -> None:
        set_skills_change_notifier(None)
        try:
            if self.client is not None:
                self.run(self.client.aclose())
            self.run(self.engine.dispose())
        finally:
            self.loop.close()

    def _count(self, what: str) -> None:
        self.reached[what] += 1
        if self.counting:
            COVERAGE[what] += 1

    def as_person(self, person: str) -> httpx.AsyncClient:
        self.acting[0] = self.users[person]
        assert self.client is not None
        return self.client

    # ── Steps ────────────────────────────────────────────────────────────────

    def _step(self, change: Any) -> Any:
        """One call, with what every agent got before and after it, so the
        invariant can see who should have been re-synced."""
        before = {agent: self.model.gets(agent) for agent in AGENTS}
        self.notifier.changed.clear()
        self.notifier.nudged.clear()
        result = change()
        self._moved = {
            agent for agent in AGENTS if self.model.gets(agent) != before[agent]
        }
        return result

    def nothing_yet(self) -> None:
        self._moved = set()

    @initialize(target=made)
    def some_skills_to_start_with(self) -> Any:
        """Ada's private `beta` on her room, and Grace's shared `alpha` beside
        it. Coverage measures what the search reaches, not this."""
        self.counting = False
        ada_beta = self.make_skill("ada", "beta")
        grace_alpha = self.make_skill("grace", "alpha")
        self.share_or_unshare(grace_alpha, True)
        self.owner_puts_on_their_room(ada_beta, "ada-room")
        self.counting = True
        return multiple(ada_beta, grace_alpha)

    @rule(target=made, person=st.sampled_from(PEOPLE), name=st.sampled_from(NAMES))
    def make_skill(self, person: str, name: str) -> Any:
        def go() -> str | None:
            answer = self.run(
                self.as_person(person).post(
                    "/gateway/skills",
                    json={"slug": name, "title": name, "content": f"# {name}\n"},
                )
            )
            mine = any(
                h.owner == person and h.name == name for h in self.model.skills.values()
            )
            if mine:
                assert answer.status_code == 409, answer.text
                return None
            assert answer.status_code == 201, answer.text
            skill_id = str(answer.json()["id"])
            self.model.skills[skill_id] = Held(owner=person, name=name)
            return skill_id

        made = self._step(go)
        if made is not None:
            return made
        # Theirs already: the bundle gets that one again, and now and then a
        # skill from the other workspace, which no call here may reach.
        return next(
            (
                skill_id
                for skill_id, held in self.model.skills.items()
                if held.owner == person and held.name == name
            ),
            self.carol_skill,
        )

    def _skill(self, skill_id: str) -> Held | None:
        return self.model.skills.get(skill_id)

    @rule(skill_id=made, room=st.sampled_from(list(ROOMS)))
    def owner_puts_on_their_room(self, skill_id: str, room: str) -> None:
        """The room's owner puts a skill on it: the call that mostly lands."""
        self.put_on_room(ROOMS[room], room, skill_id)

    def _same_name_while_sharing_off(self) -> list[tuple[str, str]]:
        if self.model.sharing_on:
            return []
        choices: list[tuple[str, str]] = []
        for room, on_room in self.model.on_room.items():
            owner = ROOMS[room]
            other_names = {
                self.model.skills[other].name
                for other in on_room
                if self.model.skills[other].owner != owner
            }
            if not other_names:
                continue
            for skill_id, held in self.model.skills.items():
                if (
                    held.owner == owner
                    and held.name in other_names
                    and skill_id not in on_room
                ):
                    choices.append((room, skill_id))
        return choices

    @precondition(lambda self: bool(self._same_name_while_sharing_off()))
    @rule(pick=st.integers(0, 100))
    def owner_puts_same_name_while_sharing_off(self, pick: int) -> None:
        """With sharing off, a room's owner puts their own skill of a name
        another owner's skill on that room already carries."""
        choices = self._same_name_while_sharing_off()
        room, skill_id = choices[pick % len(choices)]
        self.put_on_room(ROOMS[room], room, skill_id)

    def _rename_to_collide_on_room(self) -> list[tuple[str, str]]:
        choices: list[tuple[str, str]] = []
        for on_room in self.model.on_room.values():
            for skill_id in on_room:
                held = self.model.skills[skill_id]
                if held.shared:
                    continue
                for other in on_room:
                    if other == skill_id:
                        continue
                    target = self.model.skills[other].name
                    if target == held.name:
                        continue
                    if any(
                        h.owner == held.owner and h.name == target
                        for h in self.model.skills.values()
                    ):
                        continue
                    choices.append((skill_id, target))
        return choices

    @precondition(lambda self: bool(self._rename_to_collide_on_room()))
    @rule(pick=st.integers(0, 100))
    def rename_private_room_skill_to_collide(self, pick: int) -> None:
        """Rename a private skill on a room to match another skill's name on
        that same room."""
        choices = self._rename_to_collide_on_room()
        skill_id, target = choices[pick % len(choices)]
        self.rename(skill_id, target)

    @rule(
        person=st.sampled_from(PEOPLE), room=st.sampled_from(list(ROOMS)), skill_id=made
    )
    def put_on_room(self, person: str, room: str, skill_id: str) -> None:
        def go() -> None:
            answer = self.run(
                self.as_person(person).post(
                    f"/gateway/rooms/{self.room_ids[room]}/skills/{skill_id}"
                )
            )
            model = self.model
            held = self._skill(skill_id)
            if not model.in_room(person, room):
                expected = 404
            elif ROOMS[room] != person:
                expected = 403
            elif held is None or not model.may_use(person, skill_id):
                expected = 404
            elif skill_id in model.on_room[room]:
                expected = 201
            elif any(
                model.skills[other].name == held.name and model.may_use(person, other)
                for other in model.on_room[room]
            ):
                expected = 409
            else:
                expected = 201
                model.on_room[room].append(skill_id)
                self._count("a skill put on a room")
            assert answer.status_code == expected, (expected, answer.text)

        self._step(go)

    @rule(
        person=st.sampled_from(PEOPLE), room=st.sampled_from(list(ROOMS)), skill_id=made
    )
    def take_off_room(self, person: str, room: str, skill_id: str) -> None:
        def go() -> None:
            answer = self.run(
                self.as_person(person).delete(
                    f"/gateway/rooms/{self.room_ids[room]}/skills/{skill_id}"
                )
            )
            model = self.model
            held = self._skill(skill_id)
            owns = held is not None and held.owner == person
            if not model.in_room(person, room):
                expected = 404
            elif ROOMS[room] != person and not owns:
                expected = 403
            else:
                expected = 204
                if skill_id in model.on_room[room]:
                    model.on_room[room].remove(skill_id)
            assert answer.status_code == expected, (expected, answer.text)

        self._step(go)

    @rule(skill_id=made, share=st.booleans())
    def share_or_unshare(self, skill_id: str, share: bool) -> None:
        held = self._skill(skill_id)
        if held is None:
            return

        def go() -> None:
            verb = "share" if share else "unshare"
            answer = self.run(
                self.as_person(held.owner).post(f"/gateway/skills/{skill_id}/{verb}")
            )
            if share and not self.model.sharing_on:
                assert answer.status_code >= 400, answer.text
                return
            assert answer.status_code == 200, answer.text
            held.shared = share
            if not share:
                self.model.prune(ROOMS, only=skill_id)

        self._step(go)

    @rule(on=st.booleans())
    def sharing_switch(self, on: bool) -> None:
        def go() -> None:
            answer = self.run(
                self.as_person(ADMIN).put(
                    "/gateway/skills/sharing-setting",
                    json={"members_can_share_skills": on},
                )
            )
            assert answer.status_code == 200, answer.text
            if not on and any(
                self.model.skills[s].shared
                for ids in self.model.on_room.values()
                for s in ids
            ):
                self._count("the sharing switch turned off with a shared room skill")
            self.model.sharing_on = on

        self._step(go)

    @rule(skill_id=made, name=st.sampled_from(NAMES))
    def rename(self, skill_id: str, name: str) -> None:
        held = self._skill(skill_id)
        if held is None or held.name == name:
            return

        def go() -> None:
            answer = self.run(
                self.as_person(held.owner).patch(
                    f"/gateway/skills/{skill_id}", json={"slug": name}
                )
            )
            taken = any(
                h.owner == held.owner and h.name == name
                for h in self.model.skills.values()
            )
            if held.shared:
                # A shared skill keeps its short name; its owner makes it
                # private first.
                assert answer.status_code >= 400, answer.text
                return
            if taken:
                assert answer.status_code == 409, answer.text
                return
            assert answer.status_code == 200, answer.text
            held.name = name

        self._step(go)

    @rule(skill_id=made)
    def delete(self, skill_id: str) -> None:
        held = self._skill(skill_id)
        if held is None:
            return

        def go() -> None:
            answer = self.run(
                self.as_person(held.owner).delete(f"/gateway/skills/{skill_id}")
            )
            assert answer.status_code == 204, answer.text
            del self.model.skills[skill_id]
            for ids in self.model.on_room.values():
                if skill_id in ids:
                    ids.remove(skill_id)

        self._step(go)

    @rule(
        agent=st.sampled_from(list(AGENTS)),
        room=st.sampled_from(list(ROOMS)),
        join=st.booleans(),
    )
    def join_or_leave(self, agent: str, room: str, join: bool) -> None:
        def go() -> None:
            async def change() -> None:
                with tenant_scope(TENANT_ZERO_ID):
                    async with self.factory() as session:
                        store = RoomStore()
                        if join:
                            await store.add_agents(
                                session, self.room_ids[room], [self.agent_ids[agent]]
                            )
                        else:
                            await store.remove_agents(
                                session, self.room_ids[room], [self.agent_ids[agent]]
                            )
                        await session.commit()

            self.run(change())
            if join:
                if agent not in self.model.members[room] and self.model.on_room[room]:
                    self._count("an agent joined a room with skills")
                self.model.members[room].add(agent)
            else:
                self.model.members[room].discard(agent)
                self.model.prune([room])

        self._step(go)

    @rule(agent=st.just("spare-bot"))
    def transfer(self, agent: str) -> None:
        current = self.model.agent_owner[agent]
        new = next(p for p in PEOPLE if p != current)

        def go() -> None:
            async def change() -> None:
                with tenant_scope(TENANT_ZERO_ID):
                    async with self.factory() as session:
                        await transfer_ownership(
                            session,
                            tenant_id=TENANT_ZERO_ID,
                            kind="agent",
                            resource_id=self.agent_ids[agent],
                            new_owner_id=self.users[new].id,
                            caller=Principal(
                                self.users[current].id,
                                is_admin=False,
                                is_operator=False,
                            ),
                            keyring=TEST_KEYRING,
                        )
                        await session.commit()

            self.run(change())
            self.model.agent_owner[agent] = new
            self.model.prune(r for r in ROOMS if agent in self.model.members[r])
            self._count("an agent changed owner")

        self._step(go)

    @rule(person=st.sampled_from(PEOPLE), room=st.sampled_from(list(ROOMS)))
    def put_on_a_skill_from_another_workspace(self, person: str, room: str) -> None:
        def go() -> None:
            answer = self.run(
                self.as_person(person).post(
                    f"/gateway/rooms/{self.room_ids[room]}/skills/{self.carol_skill}"
                )
            )
            assert answer.status_code in (403, 404), answer.text

        self._step(go)

    # ── What holds ───────────────────────────────────────────────────────────

    async def _resolved(self) -> dict[str, dict[str, list[str]]]:
        with tenant_scope(TENANT_ZERO_ID):
            async with self.factory() as session:
                resolved = await resolve_agents_room_skills(
                    session, list(self.agent_ids.values())
                )
                store = SkillStore()
                # Nothing of the second workspace is read from the first.
                assert (
                    await store.list_room_attachments(session, [self.carol_room]) == []
                )
                assert await store.agents_receiving(session, [self.carol_skill]) == []
        by_id = {room_id: room for room, room_id in self.room_ids.items()}
        return {
            agent: {
                by_id[room_id]: ids
                for room_id, ids in (
                    resolved[agent_id].rooms if agent_id in resolved else {}
                ).items()
            }
            for agent, agent_id in self.agent_ids.items()
        }

    @invariant()
    def each_agent_gets_what_the_model_says(self) -> None:
        got = self.run(self._resolved())
        for agent in AGENTS:
            expected = self.model.gets(agent)
            assert got[agent] == expected, (agent, got[agent], expected)
            for room, ids in expected.items():
                owner = self.model.agent_owner[agent]
                if any(self.model.skills[s].owner != owner for s in ids):
                    self._count("an agent sent a room skill another owner shared")
                if len(
                    {self.model.skills[s].name for s in self.model.on_room[room]}
                ) < len(self.model.on_room[room]):
                    self._count("two skills of one name on a room")
        for room, ids in self.model.on_room.items():
            for agent in self.model.members[room]:
                owner = self.model.agent_owner[agent]
                if any(
                    not self.model.skills[s].shared
                    and self.model.skills[s].owner != owner
                    for s in ids
                ):
                    self._count(
                        "a private skill on a room kept from another owner's agent"
                    )

    @invariant()
    def whoever_it_changed_for_was_resynced(self) -> None:
        moved = getattr(self, "_moved", set())
        if not moved:
            return
        told = {agent_id for changed in self.notifier.changed for agent_id in changed}
        nudged = {
            agent_id for revisions in self.notifier.nudged for agent_id in revisions
        }
        # Only an agent Switch runs has a device to tell; the spare one reads
        # its rooms' skills as it asks for them.
        for agent in moved & set(MANAGED):
            assert self.agent_ids[agent] in told, (agent, "not re-synced")
            assert self.agent_ids[agent] in nudged, (agent, "device never told")


def machine_on(url: str) -> type[RoomSkillsMachine]:
    """The machine, on the database at `url`."""
    return type("RoomSkillsMachineOnPostgres", (RoomSkillsMachine,), {"url": url})

"""Whose skills are whose, and what an agent is delivered, on Postgres.

Two workspaces. In the first, Alice has two agents, one of them allowed to
manage agents, Bob has one, and Dana, who administers the workspace, has one.
In the second, Alice has one agent, allowed to manage agents, and Carol has
none. People call the gateway's skill routes through the assembled app; agents
call their skill tools in a turn their owner started; and an agent is deleted
now and then. Every call names a caller, the workspace they act in, and a
skill and an agent drawn from the whole of both workspaces, so most calls
reach for something that is not the caller's.

The model is small: each skill, by workspace, owner and name, with what it
holds now; which agent wears which skill; and which agents are gone. It says
what each call answers, down to the sentence a tool refuses with. After every
step the rows themselves are compared with it, and after every step that
changed it, every door is read as well: each person's list, and each agent's
skills as its owner's page, its own `list_skills` and its controller's
assignment show them. A step the model says changed nothing must leave every
row as it was.

Names come from a pool of three, so that Alice has the same name in both
workspaces and Bob has names of Alice's. What a skill holds is told apart by
tokens: every body, description and file written gets one no other has, so a
door that shows a token the model does not put there shows someone else's
skill, or an old copy.

The calls are made on a connection that row-level security does not bind, so
what holds here holds by the code's own filters.

The bytes of a skill's files are kept in the database or in S3, and a run of
the search draws which before it makes its first skill. S3 is the store the
server uses, over an object client that keeps the objects in memory and
without its delete worker: so a run shows that what was saved is what is read
and delivered, not that a delete leaves an object another skill still needs.
The walks written out by hand keep their files in the database.
"""

from __future__ import annotations

import asyncio
import io
import itertools
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock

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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.auth import ControllerPrincipal
from switch_core.bridges.agent.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.agent_management import (
    disable_agent_management,
    enable_agent_management,
)
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.registry import declared_operations
from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentController,
    AgentDefinition,
    Room,
    Skill,
    SkillFile,
    Tenant,
    User,
    agent_user_skills,
    require_tenant_id,
)
from switch_core.db.stores.agent_controller_store import AgentControllerStore
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.db.stores.user_store import UserStore
from switch_core.management.service import ManagementService
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, set_skill_limits
from switch_core.skill_object_client import InMemoryObjectClient
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from switch_core.skills_service import SkillAttachLimitError, set_skills_change_notifier
from switch_core.tenant_context import tenant_scope
from tests.conftest import empty_the_database
from tests.switch_core.bridges.agent.skill_tools_harness import (
    FakeProtocol,
    RecordingNotifier,
    add_member_client,
    add_room_message,
    add_turn_under_way,
    caller_session,
)
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.gateway.skills_route_harness import gateway_client

# ── The world ────────────────────────────────────────────────────────────────

ONE = "the first workspace"
TWO = "the second workspace"


@dataclass(frozen=True)
class Caller:
    """A person, and the workspace they are acting in."""

    person: str
    workspace: str

    def __str__(self) -> str:
        return f"{self.person} in {self.workspace}"


ALICE = Caller("alice", ONE)
ALICE_IN_TWO = Caller("alice", TWO)
BOB = Caller("bob", ONE)
DANA = Caller("dana", ONE)
CAROL = Caller("carol", TWO)
#: Everyone, in each workspace they belong to.
CALLERS = (ALICE, ALICE_IN_TWO, BOB, DANA, CAROL)
ADMIN = "dana"


@dataclass(frozen=True)
class AgentSpec:
    name: str
    workspace: str
    owner: str
    manages: bool


AGENTS = {
    spec.name: spec
    for spec in (
        AgentSpec("alice-one", ONE, "alice", manages=True),
        AgentSpec("alice-two", ONE, "alice", manages=False),
        AgentSpec("bob-one", ONE, "bob", manages=False),
        AgentSpec("dana-one", ONE, "dana", manages=False),
        AgentSpec("alice-far", TWO, "alice", manages=True),
    )
}
NAMES = ("notes", "plans", "rules")
#: How many skills an agent may wear here. The server's own limit is 16; it is
#: lowered so that three names are enough to reach it.
LIMIT = 2
#: How many agents a run may delete, so that some are always left to act.
MAY_GO = 2

#: An agent with another of the same owner's, in its workspace or the other.
SIBLINGS = tuple(
    (one, other)
    for one in sorted(AGENTS)
    for other in sorted(AGENTS)
    if one != other and AGENTS[one].owner == AGENTS[other].owner
)
#: Which agent calls a tool, and which agent it names: itself by saying
#: nothing, any agent in either workspace, or another of its owner's.
REACHES = st.one_of(
    st.tuples(st.sampled_from(sorted(AGENTS)), st.none()),
    st.tuples(st.sampled_from(sorted(AGENTS)), st.sampled_from(sorted(AGENTS))),
    st.sampled_from(SIBLINGS),
)

FILE_SETS: tuple[tuple[str, ...], ...] = (
    (),
    ("notes.md",),
    ("notes.md", "steps/first.md"),
)
CHANGES = ("body", "description", "files", "name", "name in the header")

_TOKEN = re.compile(r"tok\d{5}")
_HEADER_NAME = re.compile(r"^name: (.*)$", re.MULTILINE)

# What a refused call is told, written out here rather than read from the code.
_NO_SKILL = "Skill not found"
_NO_AGENT = "Agent not found"
_NOT_THE_OWNER = "Only the agent's owner can manage its skills"
_TAKEN = "You already have a skill named '{}'"
_AT_THE_LIMIT = (
    f"An agent can have at most {LIMIT} skills total "
    "(including built-in template skills)"
)
_NOT_WORN = "Skill {!r} is not attached to this agent"
_NOT_IN_THE_LIBRARY = (
    "Skill {!r} not found in your owner's Library. To attach a skill someone "
    "shares, pass its 'skill_id' from list_skills(scope='shared')."
)
_NOT_ATTACHED = "Skill {!r} is not attached to {}."
_NOT_THE_OWNERS_AGENT = "Managed agent {!r} not found for your owner."
_MAY_NOT_MANAGE = (
    "Agent {0} is not allowed to manage agents. Ask your owner to enable 'can "
    "manage agents' for {0} on its agent page in the Switch gateway."
)
_NO_SUCH_AGENT = "Unknown agent: {}"

Refusal = tuple[type[Exception], str]


# ── The model ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Held:
    """A skill as the model has it: whose it is, and what it holds now."""

    id: str
    workspace: str
    owner: str
    name: str
    body: str
    description: str
    files: tuple[tuple[str, str], ...]

    @property
    def tokens(self) -> frozenset[str]:
        """The tokens its SKILL.md shows: its body's and its description's."""
        return frozenset({self.body, *_TOKEN.findall(self.description)})


@dataclass(frozen=True)
class Rows:
    """What the tables hold: skills, their files, attachments and agents."""

    skills: tuple[tuple[Any, ...], ...]
    files: tuple[tuple[Any, ...], ...]
    worn: tuple[tuple[Any, ...], ...]
    agents: tuple[str, ...]


def _body(token: str) -> str:
    return f"# Notes\n\nRemember {token}.\n"


def _description(token: str) -> str:
    return f"Use for {token}."


def _shown(content: str) -> tuple[str | None, frozenset[str]]:
    """The name a SKILL.md gives in its header, and the tokens it holds."""
    name = _HEADER_NAME.search(content)
    return (name.group(1) if name else None, frozenset(_TOKEN.findall(content)))


def _archive(entries: dict[str, str]) -> bytes:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, text in entries.items():
            archive.writestr(path, text)
    return held.getvalue()


# ── What the search is there to reach ────────────────────────────────────────

#: Where a run keeps the bytes of its skills' files.
FILES_KEPT_IN = ("the database", "S3")

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = (
    "a run with its files in S3",
    "a foreign read refused",
    "a cross-workspace write refused",
    "a cross-workspace tool call refused",
    "an attach to someone else's agent refused",
    "a taken name refused",
    "an attach refused at the limit",
    "a delivery after an edit",
    "a tool acting on another agent of the owner",
    "an agent deleted while it had skills",
)


class SkillsMachine(RuleBasedStateMachine):
    url: ClassVar[str]

    #: Every skill a run has made, deleted ones too: a call naming one that is
    #: gone is refused like any other that is not the caller's.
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

    def _set_up(self) -> None:
        self.run(empty_the_database(self.engine))
        self.factory = create_session_factory(self.engine)
        self.users: dict[str, User] = {}
        self.workspaces: dict[str, str] = {ONE: TENANT_ZERO_ID}
        self.agent_ids: dict[str, str] = {}
        self.rooms: dict[str, str] = {}
        self.controllers: dict[tuple[str, str], str] = {}
        self.member_clients: dict[tuple[str, str], Any] = {}
        self.run(self._seed())

        # The people's door: the gateway app, whoever `acting` and `acting_in`
        # name being signed in.
        self.acting: list[User] = [self.users["alice"]]
        self.acting_in: list[str] = [TENANT_ZERO_ID]
        self.client = gateway_client(
            self.factory, user_ref=self.acting, tenant_id_ref=self.acting_in
        )
        # The agents' door: their tools, as the front doors call them.
        init_operations_protocol(FakeProtocol(self.factory))  # type: ignore[arg-type]
        enable_agent_management(object())  # type: ignore[arg-type]
        set_skills_change_notifier(RecordingNotifier())  # type: ignore[arg-type]
        set_skill_limits(replace(DEFAULT_SKILL_LIMITS, max_skills_per_agent=LIMIT))
        self.operations = declared_operations()
        # What a controller is handed: the real read, on a service that holds
        # only what that read uses.
        self.management = ManagementService(
            settings=SimpleNamespace(feature_flags={"skills": True}),  # type: ignore[arg-type]
            signals=MagicMock(),
            user_changes=MagicMock(),
            controllers=AgentControllerStore(),
            definitions=AgentDefinitionStore(),
            operations=MagicMock(),
            api_keys=MagicMock(),
            agents=AgentStore(),
            rooms=RoomStore(),
            processes=MagicMock(),
            presence=MagicMock(),
            clock=lambda: datetime.now(UTC),
            telemetry=None,
            session_factory=self.factory,
        )

        # The model.
        self.skills: dict[str, Held] = {}
        self.worn: set[tuple[str, str]] = set()
        self.gone: set[str] = set()
        #: Skills changed while an agent wore them, until a delivery shows the
        #: change.
        self.changed_while_worn: set[str] = set()
        #: Who made each skill, and where: not the model's, only so that a
        #: call can be drawn as its owner's.
        self.made_by: dict[str, Caller] = {}
        self._tokens = itertools.count(1)
        self._model_when_last_read: Any = None
        self._rows_when_last_read: Rows | None = None
        #: The model has changed since the doors were last read.
        self._doors_are_behind = False
        #: What this run reached, for a fixed scenario to say it went where it
        #: was written to go; `COVERAGE` is the search's, over every run.
        self.reached: Counter[str] = Counter()
        self.counting = True

    async def _seed(self) -> None:
        with tenant_scope(TENANT_ZERO_ID):
            async with self.factory() as session:
                second = Tenant(slug="second", name="Second")
                session.add(second)
                await session.flush()
                self.workspaces[TWO] = second.id
                for person in dict.fromkeys(caller.person for caller in CALLERS):
                    user = User(
                        name=person, email=f"{person}@example.invalid", role="user"
                    )
                    session.add(user)
                    await session.flush()
                    self.users[person] = user
                await session.commit()
        # A session works in the workspace it was opened in, so each
        # workspace's rows are added from a session of its own.
        for workspace, tenant_id in self.workspaces.items():
            with tenant_scope(tenant_id):
                async with self.factory() as session:
                    for caller in CALLERS:
                        if caller.workspace != workspace:
                            continue
                        admin = caller.person == ADMIN
                        await UserStore().add_membership(
                            session,
                            tenant_id=tenant_id,
                            user_id=self.users[caller.person].id,
                            role="admin" if admin else "member",
                            organization_role="org_admin" if admin else "member",
                        )
                    for spec in AGENTS.values():
                        if spec.workspace == workspace:
                            await self._seed_agent(session, spec)
                    await session.commit()

    async def _seed_agent(self, session: Any, spec: AgentSpec) -> None:
        """An agent only its owner can address, on a machine of its owner's,
        in a turn its owner started."""
        owner = self.users[spec.owner]
        agent = await add_agent(session, name=spec.name, owner_id=owner.id)
        agent.addressing_policy = owner_only_policy([]).model_dump()
        agent.can_manage_agents = spec.manages
        self.agent_ids[spec.name] = agent.id

        machine = (spec.workspace, spec.owner)
        if machine not in self.controllers:
            controller = AgentController(
                owner_id=owner.id,
                name=f"{spec.owner}'s machine",
                kind="console",
                features=["skills.isolated"],
            )
            session.add(controller)
            await session.flush()
            self.controllers[machine] = controller.id
            self.member_clients[machine] = await add_member_client(session, owner)
        session.add(
            AgentDefinition(
                tenant_id=require_tenant_id(),
                agent_id=agent.id,
                owner_id=owner.id,
                controller_id=self.controllers[machine],
                revision=1,
                desired_state="running",
                definition={"provider": "claude", "instructions": "Hi"},
            )
        )

        room = Room(
            tenant_id=require_tenant_id(),
            name=f"{spec.name}'s room",
            description="",
            transport_room_id=f"!{spec.name}:local",
            owner_id=owner.id,
        )
        session.add(room)
        await session.flush()
        asked = await add_room_message(session, room.id, self.member_clients[machine])
        await add_turn_under_way(
            session,
            agent_id=agent.id,
            session_id="one",
            room_id=room.id,
            message_id=asked,
        )
        self.rooms[spec.name] = room.id

    def run(self, coroutine: Any) -> Any:
        return self.loop.run_until_complete(coroutine)

    def teardown(self) -> None:
        self._release()

    def keep_files_in(self, where: str) -> None:
        """Before a run's first skill is made: the store its files go to."""
        if where == "S3":
            set_skill_blob_store(
                DefaultSkillBlobStore(
                    write_mode="s3",
                    object_client=InMemoryObjectClient(),
                    key_prefix="machine",
                    cache_max_bytes=4 * 1024 * 1024,
                )
            )
            self._count("a run with its files in S3")
        else:
            reset_skill_blob_store()

    def _release(self) -> None:
        reset_skill_blob_store()
        set_skill_limits(DEFAULT_SKILL_LIMITS)
        set_skills_change_notifier(None)
        disable_agent_management()
        try:
            if self.client is not None:
                self.run(self.client.aclose())
            self.run(self.engine.dispose())
            self.run(self.loop.shutdown_default_executor())
        finally:
            self.loop.close()

    def _count(self, what: str) -> None:
        self.reached[what] += 1
        if self.counting:
            COVERAGE[what] += 1

    # ── Reading the model ────────────────────────────────────────────────────

    def _token(self) -> str:
        return f"tok{next(self._tokens):05d}"

    def _files(self, paths: tuple[str, ...]) -> dict[str, str]:
        return {path: self._token() for path in paths}

    def _named(self, workspace: str, owner: str, name: str) -> Held | None:
        for skill in self.skills.values():
            if (skill.workspace, skill.owner, skill.name) == (workspace, owner, name):
                return skill
        return None

    def _own(self, who: Caller, skill_id: str) -> Held | None:
        """The skill, if it is the caller's in the workspace they act in."""
        skill = self.skills.get(skill_id)
        if skill is None or (skill.workspace, skill.owner) != (
            who.workspace,
            who.person,
        ):
            return None
        return skill

    def _library(self, workspace: str, owner: str) -> list[Held]:
        return sorted(
            (
                skill
                for skill in self.skills.values()
                if (skill.workspace, skill.owner) == (workspace, owner)
            ),
            key=lambda skill: skill.name,
        )

    def _wears(self, agent: str) -> list[Held]:
        return sorted(
            (self.skills[skill] for wearer, skill in self.worn if wearer == agent),
            key=lambda skill: skill.name,
        )

    def _wearers(self, skill_id: str) -> set[str]:
        return {wearer for wearer, skill in self.worn if skill == skill_id}

    def _replace(self, skill: Held, **changes: Any) -> Held:
        after = replace(skill, **changes)
        self.skills[skill.id] = after
        if self._wearers(skill.id):
            self.changed_while_worn.add(skill.id)
        return after

    def _someone_elses_here(self, who: Caller, skill_id: str) -> bool:
        skill = self.skills.get(skill_id)
        return (
            skill is not None
            and skill.workspace == who.workspace
            and skill.owner != who.person
        )

    def _own_elsewhere(self, who: Caller, skill_id: str) -> bool:
        skill = self.skills.get(skill_id)
        return (
            skill is not None
            and skill.owner == who.person
            and skill.workspace != who.workspace
        )

    # ── Who calls ────────────────────────────────────────────────────────────
    #
    # A caller, a skill and an agent drawn apart are seldom each other's: the
    # owner's own read came up once in five hundred steps. So half the calls
    # are drawn as the skill's owner's, and the other half stay as drawn.

    def _caller(self, drawn: Caller, skill: str, as_owner: bool) -> Caller:
        """Whoever was drawn, or whoever made the skill, acting where they
        made it."""
        return self.made_by[skill] if as_owner else drawn

    def _caller_and_agent(
        self, drawn: Caller, skill: str, agent: str, as_owner: bool
    ) -> tuple[Caller, str]:
        """As `_caller`, and with it an agent of that person's in that
        workspace if they have one: the drawn agent picks which."""
        if not as_owner:
            return drawn, agent
        who = self.made_by[skill]
        theirs = [
            name
            for name, spec in sorted(AGENTS.items())
            if (spec.workspace, spec.owner) == (who.workspace, who.person)
        ]
        if not theirs:
            return who, agent
        return who, theirs[sorted(AGENTS).index(agent) % len(theirs)]

    # ── The two doors ────────────────────────────────────────────────────────

    def _as(self, who: Caller, method: str, path: str, **sent: Any) -> httpx.Response:
        """A request to the gateway, signed in as `who.person` and acting in
        `who.workspace`."""
        assert self.client is not None
        self.acting[0] = self.users[who.person]
        self.acting_in[0] = self.workspaces[who.workspace]
        with tenant_scope(self.acting_in[0]):
            return self.run(self.client.request(method, f"/gateway{path}", **sent))

    def _tool(
        self, agent: str, operation: str, **arguments: Any
    ) -> tuple[dict[str, Any] | None, Refusal | None]:
        """A call to one of `agent`'s skill tools, from the turn its owner
        started: what it answered, or what it was refused with."""
        context = CallContext(
            agent_id=self.agent_ids[agent],
            session_key=None,
            session=caller_session("one", self.rooms[agent]),
        )

        async def call() -> dict[str, Any]:
            with call_context(context):
                return await self.operations[operation].fn(**arguments)

        with tenant_scope(self.workspaces[AGENTS[agent].workspace]):
            try:
                return self.run(call()), None
            except (PermissionError, ValueError) as refused:
                return None, (type(refused), str(refused))

    @staticmethod
    def _answered(
        what: str, response: httpx.Response, status: int, detail: str | None = None
    ) -> None:
        assert response.status_code == status, (
            f"{what}: expected {status}, got {response.status_code} {response.text}"
        )
        if detail is not None:
            assert response.json()["detail"] == detail, f"{what}: {response.text}"

    @staticmethod
    def _told(what: str, got: Refusal | None, expected: Refusal | None) -> None:
        assert got == expected, (
            f"{what}: expected {expected or 'to go through'}, got {got or 'through'}"
        )

    # ── A run starts with something to reach for ─────────────────────────────

    @initialize(target=made, files_kept_in=st.sampled_from(FILES_KEPT_IN))
    def some_skills_to_start_with(self, files_kept_in: str) -> Any:
        """Alice's `notes` in the first workspace, worn by her first agent,
        with her `plans` and `rules` unattached beside it; Bob's `notes`; and
        Alice's `plans` in the second. Coverage measures what the search
        reaches, not this, apart from where the run keeps its files."""
        self.keep_files_in(files_kept_in)
        self.counting = False
        alices = self.create(ALICE, NAMES[0])
        self.attach(ALICE, alices, "alice-one")
        alices_plans = self.create(ALICE, NAMES[1])
        alices_rules = self.create(ALICE, NAMES[2])
        bobs = self.create(BOB, NAMES[0])
        far = self.create(ALICE_IN_TWO, NAMES[1])
        self.counting = True
        return multiple(alices, alices_plans, alices_rules, bobs, far)

    # ── People, through the gateway ──────────────────────────────────────────

    @rule(
        target=made,
        who=st.sampled_from(CALLERS),
        name=st.sampled_from(NAMES),
        files=st.sampled_from(FILE_SETS),
    )
    def create(self, who: Caller, name: str, files: tuple[str, ...] = ()) -> Any:
        body, description = self._token(), _description(self._token())
        held = self._files(files)
        response = self._as(
            who,
            "POST",
            "/skills",
            json={
                "slug": name,
                "description": description,
                "content": _body(body),
                "files": held,
            },
        )
        what = f"{who} creates {name}"
        if self._named(who.workspace, who.person, name) is not None:
            self._answered(what, response, 409, _TAKEN.format(name))
            self._count("a taken name refused")
            return multiple()
        self._answered(what, response, 201)
        skill = Held(
            id=response.json()["id"],
            workspace=who.workspace,
            owner=who.person,
            name=name,
            body=body,
            description=description,
            files=tuple(sorted(held.items())),
        )
        self.skills[skill.id] = skill
        self.made_by[skill.id] = who
        return skill.id

    @rule(who=st.sampled_from(CALLERS), skill=made, as_owner=st.booleans())
    def read(self, who: Caller, skill: str, as_owner: bool = False) -> None:
        who = self._caller(who, skill, as_owner)
        response = self._as(who, "GET", f"/skills/{skill}")
        what = f"{who} reads {skill}"
        mine = self._own(who, skill)
        if mine is None:
            self._answered(what, response, 404, _NO_SKILL)
            if self._someone_elses_here(who, skill):
                self._count("a foreign read refused")
            return
        self._answered(what, response, 200)
        got = response.json()
        assert (got["slug"], got["description"]) == (mine.name, mine.description), what
        assert _shown(got["content"]) == (mine.name, mine.tokens), f"{what}: {got}"
        assert got["files"] == dict(mine.files), f"{what}: {got}"
        assert sorted(agent["name"] for agent in got["attached_agents"]) == sorted(
            self._wearers(skill)
        ), f"{what}: {got}"
        assert all(
            agent["controller_supports_skills"] is True
            for agent in got["attached_agents"]
        ), f"{what}: {got}"

    @rule(
        who=st.sampled_from(CALLERS),
        skill=made,
        change=st.sampled_from(CHANGES),
        name=st.sampled_from(NAMES),
        files=st.sampled_from(FILE_SETS),
        as_owner=st.booleans(),
    )
    def edit(
        self,
        who: Caller,
        skill: str,
        change: str,
        name: str = NAMES[0],
        files: tuple[str, ...] = (),
        as_owner: bool = False,
    ) -> None:
        who = self._caller(who, skill, as_owner)
        token = self._token()
        sent: dict[str, Any]
        after: dict[str, Any]
        if change == "body":
            sent, after = {"content": _body(token)}, {"body": token}
        elif change == "description":
            sent = {"description": _description(token)}
            after = {"description": _description(token)}
        elif change == "files":
            held = self._files(files)
            sent, after = {"files": held}, {"files": tuple(sorted(held.items()))}
        elif change == "name":
            sent, after = {"slug": name}, {"name": name}
        else:
            # A header's name renames the skill, as the editor's own save does.
            sent = {"content": f"---\nname: {name}\n---\n\n{_body(token)}"}
            after = {"name": name, "body": token}
        response = self._as(who, "PATCH", f"/skills/{skill}", json=sent)
        what = f"{who} edits {skill} ({change}, {name})"
        mine = self._own(who, skill)
        if mine is None:
            self._answered(what, response, 404, _NO_SKILL)
            if self._own_elsewhere(who, skill):
                self._count("a cross-workspace write refused")
            return
        renamed = after.get("name", mine.name) != mine.name
        if renamed and self._named(who.workspace, who.person, name) is not None:
            self._answered(what, response, 409, _TAKEN.format(name))
            self._count("a taken name refused")
            return
        self._answered(what, response, 200)
        now = self._replace(mine, **after)
        got = response.json()
        assert got["slug"] == now.name, f"{what}: {got}"
        assert _shown(got["content"]) == (now.name, now.tokens), f"{what}: {got}"

    @rule(who=st.sampled_from(CALLERS), skill=made, as_owner=st.booleans())
    def delete(self, who: Caller, skill: str, as_owner: bool = False) -> None:
        who = self._caller(who, skill, as_owner)
        response = self._as(who, "DELETE", f"/skills/{skill}")
        what = f"{who} deletes {skill}"
        if self._own(who, skill) is None:
            self._answered(what, response, 404, _NO_SKILL)
            if self._own_elsewhere(who, skill):
                self._count("a cross-workspace write refused")
            return
        self._answered(what, response, 204)
        del self.skills[skill]
        self.worn = {pair for pair in self.worn if pair[1] != skill}
        self.changed_while_worn.discard(skill)

    @rule(
        who=st.sampled_from(CALLERS),
        skill=made,
        confirm=st.booleans(),
        describe=st.booleans(),
        files=st.sampled_from(FILE_SETS),
        as_owner=st.booleans(),
    )
    def reimport(
        self,
        who: Caller,
        skill: str,
        confirm: bool = True,
        describe: bool = True,
        files: tuple[str, ...] = (),
        as_owner: bool = False,
    ) -> None:
        """The skill's folder uploaded again over it: a preview, and then, if
        `confirm`, the upload once more with what the preview answered."""
        who = self._caller(who, skill, as_owner)
        known = self.skills.get(skill)
        body, held = self._token(), self._files(files)
        description = _description(self._token()) if describe else None
        header = f"name: {known.name if known else NAMES[0]}\n"
        if description is not None:
            header += f"description: {description}\n"
        upload = {
            "file": (
                "skill.zip",
                _archive({"SKILL.md": f"---\n{header}---\n\n{_body(body)}", **held}),
                "application/zip",
            )
        }
        path = f"/skills/{skill}/reimport"
        what = f"{who} imports over {skill}"
        mine = self._own(who, skill)
        preview = self._as(who, "POST", path, files=upload)
        if mine is None:
            self._answered(what, preview, 404, _NO_SKILL)
            if confirm:
                # Saying yes to a preview that was never given is refused the
                # same way.
                forced = self._as(
                    who,
                    "POST",
                    path,
                    files=upload,
                    data={"confirm": "true", "preview_sha256": "0" * 64},
                )
                self._answered(what, forced, 404, _NO_SKILL)
                if self._own_elsewhere(who, skill):
                    self._count("a cross-workspace write refused")
            return
        self._answered(what, preview, 200)
        assert preview.json()["requires_confirmation"] is True, what
        if not confirm:
            return
        confirmed = self._as(
            who,
            "POST",
            path,
            files=upload,
            data={
                "confirm": "true",
                "preview_sha256": preview.json()["preview_sha256"],
            },
        )
        self._answered(what, confirmed, 200)
        now = self._replace(
            mine,
            body=body,
            description=description if description is not None else mine.description,
            files=tuple(sorted(held.items())),
        )
        got = confirmed.json()
        assert _shown(got["content"]) == (now.name, now.tokens), f"{what}: {got}"

    @rule(
        who=st.sampled_from(CALLERS),
        skill=made,
        agent=st.sampled_from(sorted(AGENTS)),
        as_owner=st.booleans(),
    )
    def attach(
        self, who: Caller, skill: str, agent: str, as_owner: bool = False
    ) -> None:
        who, agent = self._caller_and_agent(who, skill, agent, as_owner)
        response = self._as(
            who, "POST", f"/agents/{self.agent_ids[agent]}/skills/{skill}"
        )
        what = f"{who} attaches {skill} to {agent}"
        spec = AGENTS[agent]
        if agent in self.gone or spec.workspace != who.workspace:
            self._answered(what, response, 404, _NO_AGENT)
            if spec.owner == who.person and agent not in self.gone:
                self._count("a cross-workspace write refused")
            return
        if spec.owner != who.person:
            self._answered(what, response, 403, _NOT_THE_OWNER)
            self._count("an attach to someone else's agent refused")
            return
        if self._own(who, skill) is None:
            self._answered(what, response, 404, _NO_SKILL)
            if self._own_elsewhere(who, skill):
                self._count("a cross-workspace write refused")
            return
        if (agent, skill) in self.worn:
            self._answered(what, response, 201)
            return
        if len(self._wears(agent)) >= LIMIT:
            self._answered(what, response, 422, _AT_THE_LIMIT)
            self._count("an attach refused at the limit")
            return
        self._answered(what, response, 201)
        self.worn.add((agent, skill))

    def _unworn_own_skills(self, agent: str) -> list[str]:
        if agent in self.gone:
            return []
        spec = AGENTS[agent]
        return [
            skill_id
            for skill_id, held in self.skills.items()
            if held.workspace == spec.workspace
            and held.owner == spec.owner
            and (agent, skill_id) not in self.worn
        ]

    def _fullest_unworn(self) -> list[tuple[str, str]]:
        pairs = [
            (agent, skill_id)
            for agent in sorted(AGENTS)
            for skill_id in self._unworn_own_skills(agent)
        ]
        if not pairs:
            return []
        most = max(len(self._wears(agent)) for agent, _ in pairs)
        return [pair for pair in pairs if len(self._wears(pair[0])) == most]

    @precondition(lambda self: bool(self._fullest_unworn()))
    @rule(pick=st.integers(0, 100))
    def attach_own_unworn(self, pick: int) -> None:
        """An owner attaches one of their unworn skills in that workspace to
        the fullest live agent of theirs that can take it, so runs reach the
        per-agent attach limit."""
        choices = self._fullest_unworn()
        agent, skill_id = choices[pick % len(choices)]
        spec = AGENTS[agent]
        self.attach(Caller(spec.owner, spec.workspace), skill_id, agent)

    @rule(
        who=st.sampled_from(CALLERS),
        skill=made,
        agent=st.sampled_from(sorted(AGENTS)),
        as_owner=st.booleans(),
    )
    def detach(
        self, who: Caller, skill: str, agent: str, as_owner: bool = False
    ) -> None:
        who, agent = self._caller_and_agent(who, skill, agent, as_owner)
        response = self._as(
            who, "DELETE", f"/agents/{self.agent_ids[agent]}/skills/{skill}"
        )
        what = f"{who} detaches {skill} from {agent}"
        spec = AGENTS[agent]
        if agent in self.gone or spec.workspace != who.workspace:
            self._answered(what, response, 404, _NO_AGENT)
            if spec.owner == who.person and agent not in self.gone:
                self._count("a cross-workspace write refused")
            return
        if spec.owner != who.person:
            self._answered(what, response, 403, _NOT_THE_OWNER)
            return
        # The route does not look the skill up, so it answers 204 whether or
        # not it took anything off. A skill that is not the caller's, or is
        # hers in another workspace, was never on the agent.
        self._answered(what, response, 204)
        self.worn.discard((agent, skill))

    @rule(who=st.sampled_from(CALLERS), agent=st.sampled_from(sorted(AGENTS)))
    def look_at(self, who: Caller, agent: str) -> None:
        """The skills an agent wears, as its page in the gateway lists them."""
        response = self._as(who, "GET", f"/agents/{self.agent_ids[agent]}/skills")
        what = f"{who} looks at {agent}'s skills"
        spec = AGENTS[agent]
        if agent in self.gone or spec.workspace != who.workspace:
            self._answered(what, response, 404, _NO_AGENT)
            return
        if spec.owner != who.person:
            self._answered(what, response, 403, _NOT_THE_OWNER)
            self._count("a foreign read refused")
            return
        self._answered(what, response, 200)
        assert [(row["id"], row["slug"]) for row in response.json()] == [
            (skill.id, skill.name) for skill in self._wears(agent)
        ], f"{what}: {response.text}"

    # ── Agents, through their tools ──────────────────────────────────────────

    def _target(
        self, agent: str, to: str | None, by_id: bool
    ) -> tuple[str | None, str, Refusal | None]:
        """What a tool call is handed to name `to`, the agent the model says
        it then acts on, and what it is refused with if it may not."""
        spec = AGENTS[agent]
        if to is None or to == agent:
            wanted = None if to is None else self._call_it(to, by_id)
            return wanted, agent, None
        wanted = self._call_it(to, by_id)
        if not spec.manages:
            return wanted, to, (PermissionError, _MAY_NOT_MANAGE.format(agent))
        other = AGENTS[to]
        if to in self.gone or (other.workspace, other.owner) != (
            spec.workspace,
            spec.owner,
        ):
            if other.owner == spec.owner and to not in self.gone:
                self._count("a cross-workspace tool call refused")
            return wanted, to, (ValueError, _NOT_THE_OWNERS_AGENT.format(wanted))
        return wanted, to, None

    def _call_it(self, agent: str, by_id: bool) -> str:
        return self.agent_ids[agent] if by_id else agent

    @rule(
        target=made,
        agent=st.sampled_from(sorted(AGENTS)),
        name=st.sampled_from(NAMES),
        describe=st.booleans(),
        files=st.none() | st.sampled_from(FILE_SETS),
    )
    def agent_saves(
        self,
        agent: str,
        name: str,
        describe: bool = True,
        files: tuple[str, ...] | None = None,
    ) -> Any:
        spec = AGENTS[agent]
        body = self._token()
        description = _description(self._token()) if describe else None
        held = None if files is None else self._files(files)
        answer, refused = self._tool(
            agent,
            "save_skill",
            name=name,
            content=_body(body),
            description=description,
            files=held,
        )
        what = f"{agent} saves {name}"
        if agent in self.gone:
            unknown = _NO_SUCH_AGENT.format(self.agent_ids[agent])
            self._told(what, refused, (ValueError, unknown))
            return multiple()
        existing = self._named(spec.workspace, spec.owner, name)
        if existing is not None:
            self._told(what, refused, None)
            assert answer is not None
            assert (answer["id"], answer["created"]) == (existing.id, False), what
            changes: dict[str, Any] = {"body": body}
            if description is not None:
                changes["description"] = description
            if held is not None:
                changes["files"] = tuple(sorted(held.items()))
            self._replace(existing, **changes)
            return multiple()
        self._told(what, refused, None)
        assert answer is not None
        assert (answer["name"], answer["created"]) == (name, True), f"{what}: {answer}"
        skill = Held(
            id=answer["id"],
            workspace=spec.workspace,
            owner=spec.owner,
            name=name,
            body=body,
            description=description or "",
            files=tuple(sorted((held or {}).items())),
        )
        self.skills[skill.id] = skill
        self.made_by[skill.id] = Caller(spec.owner, spec.workspace)
        return skill.id

    @rule(
        reach=REACHES,
        name=st.sampled_from(NAMES),
        by_id=st.booleans(),
    )
    def agent_attaches(
        self, reach: tuple[str, str | None], name: str, by_id: bool = False
    ) -> None:
        agent, to = reach
        spec = AGENTS[agent]
        gone = agent in self.gone
        wanted, target, refusal = (
            (self._call_it(to, by_id) if to else None, agent, None)
            if gone
            else self._target(agent, to, by_id)
        )
        answer, refused = self._tool(
            agent, "attach_skill", name=name, agent_name=wanted
        )
        what = f"{agent} attaches {name} to {to or 'itself'}"
        if gone:
            unknown = _NO_SUCH_AGENT.format(self.agent_ids[agent])
            self._told(what, refused, (ValueError, unknown))
            return
        if refusal is not None:
            self._told(what, refused, refusal)
            return
        skill = self._named(spec.workspace, spec.owner, name)
        if skill is None:
            self._told(what, refused, (ValueError, _NOT_IN_THE_LIBRARY.format(name)))
            return
        if (target, skill.id) in self.worn:
            self._told(what, refused, None)
            assert answer is not None and answer.get("already_attached") is True, what
            return
        if len(self._wears(target)) >= LIMIT:
            self._told(what, refused, (SkillAttachLimitError, _AT_THE_LIMIT))
            self._count("an attach refused at the limit")
            return
        self._told(what, refused, None)
        assert answer == {
            "skill_id": skill.id,
            "name": name,
            "agent_id": self.agent_ids[target],
            "agent_name": target,
            "attached": True,
        }, f"{what}: {answer}"
        self.worn.add((target, skill.id))
        if target != agent:
            self._count("a tool acting on another agent of the owner")

    @rule(
        reach=REACHES,
        name=st.sampled_from(NAMES),
        by_id=st.booleans(),
    )
    def agent_detaches(
        self, reach: tuple[str, str | None], name: str, by_id: bool = False
    ) -> None:
        agent, to = reach
        spec = AGENTS[agent]
        gone = agent in self.gone
        wanted, target, refusal = (
            (self._call_it(to, by_id) if to else None, agent, None)
            if gone
            else self._target(agent, to, by_id)
        )
        answer, refused = self._tool(
            agent, "detach_skill", name=name, agent_name=wanted
        )
        what = f"{agent} detaches {name} from {to or 'itself'}"
        if gone:
            unknown = _NO_SUCH_AGENT.format(self.agent_ids[agent])
            self._told(what, refused, (ValueError, unknown))
            return
        if refusal is not None:
            self._told(what, refused, refusal)
            return
        # The tool looks for the name among what the agent wears, not in the
        # owner's library, so a skill the agent does not wear is not found
        # whether or not the owner has one of that name.
        skill = self._named(spec.workspace, spec.owner, name)
        if skill is None or (target, skill.id) not in self.worn:
            self._told(what, refused, (ValueError, _NOT_ATTACHED.format(name, target)))
            return
        self._told(what, refused, None)
        assert answer == {
            "skill_id": skill.id,
            "name": name,
            "agent_id": self.agent_ids[target],
            "agent_name": target,
            "attached": False,
        }, f"{what}: {answer}"
        self.worn.discard((target, skill.id))
        if target != agent:
            self._count("a tool acting on another agent of the owner")

    @rule(agent=st.sampled_from(sorted(AGENTS)), name=st.sampled_from(NAMES))
    def agent_reads(self, agent: str, name: str) -> None:
        answer, refused = self._tool(agent, "read_skill", name=name)
        what = f"{agent} reads {name}"
        worn = [skill for skill in self._wears(agent) if skill.name == name]
        if worn:
            self._told(what, refused, None)
            assert answer is not None
            assert _shown(answer["content"]) == (name, worn[0].tokens), (
                f"{what}: {answer}"
            )
            assert answer["files"] == [path for path, _ in worn[0].files], what
            return
        if agent in self.gone:
            unknown = _NO_SUCH_AGENT.format(self.agent_ids[agent])
            self._told(what, refused, (ValueError, unknown))
            return
        spec = AGENTS[agent]
        own = self._named(spec.workspace, spec.owner, name)
        if own is None:
            self._told(what, refused, (ValueError, _NOT_WORN.format(name)))
            return
        self._told(what, refused, None)
        assert answer is not None
        assert _shown(answer["content"]) == (name, own.tokens), f"{what}: {answer}"
        assert answer["files"] == [path for path, _ in own.files], what

    # ── The world ────────────────────────────────────────────────────────────

    @precondition(lambda self: len(self.gone) < MAY_GO)
    @rule(agent=st.sampled_from(sorted(AGENTS)))
    def delete_agent(self, agent: str) -> None:
        if agent in self.gone:
            return

        async def delete() -> None:
            async with self.factory() as session:
                await AgentStore().delete(session, self.agent_ids[agent])
                await session.commit()

        with tenant_scope(self.workspaces[AGENTS[agent].workspace]):
            self.run(delete())
        if self._wears(agent):
            self._count("an agent deleted while it had skills")
        self.gone.add(agent)
        self.worn = {pair for pair in self.worn if pair[0] != agent}

    # ── After every step ─────────────────────────────────────────────────────

    @invariant()
    def every_door_agrees_with_the_model(self) -> None:
        """The tables hold what the model holds, after every step. After a
        step that changed something in the model, every door is read again.
        After one that changed nothing, no row may have changed either, and
        then the doors, which read those rows and were read when they were
        last written, are not read a second time."""
        self.the_rows_agree_with_the_model()
        if not self._doors_are_behind:
            return
        self._each_persons_list_is_theirs()
        self._each_agent_wears_what_the_model_says()
        self.run(self._each_controller_is_handed_what_the_model_says())
        self._doors_are_behind = False

    def the_rows_agree_with_the_model(self) -> None:
        """The tables alone, without the doors: they hold what the model
        holds, and a step that changed nothing in the model changed no row.
        The search does not stop here; a walk written out does, between the
        places where it reads the doors."""
        rows = self.run(self._the_rows())
        self._the_rows_are_the_models(rows)
        model = (
            frozenset(self.skills.values()),
            frozenset(self.worn),
            frozenset(self.gone),
        )
        if model == self._model_when_last_read:
            assert rows == self._rows_when_last_read, (
                "a call that should have changed nothing changed a row"
            )
            return
        self._model_when_last_read, self._rows_when_last_read = model, rows
        self._doors_are_behind = True

    async def _the_rows(self) -> Rows:
        """Every skill, every file of one, every attachment and every agent,
        in both workspaces."""
        with tenant_scope(TENANT_ZERO_ID):
            async with self.factory() as session:
                skills = await session.execute(
                    select(
                        Skill.id,
                        Skill.tenant_id,
                        Skill.owner_id,
                        Skill.slug,
                        Skill.description,
                        # Not the model's: no call here sends a title. It is
                        # read so that a refused call may not change one.
                        Skill.title,
                    )
                )
                files = await session.execute(
                    select(
                        SkillFile.skill_id,
                        SkillFile.tenant_id,
                        SkillFile.path,
                        SkillFile.content_sha256,
                    )
                )
                worn = await session.execute(
                    select(
                        agent_user_skills.c.tenant_id,
                        agent_user_skills.c.agent_id,
                        agent_user_skills.c.skill_id,
                    )
                )
                agents = await session.execute(select(Agent.id))
                return Rows(
                    skills=tuple(sorted(tuple(row) for row in skills)),
                    files=tuple(sorted(tuple(row) for row in files)),
                    worn=tuple(sorted(tuple(row) for row in worn)),
                    agents=tuple(sorted(agents.scalars())),
                )

    def _the_rows_are_the_models(self, rows: Rows) -> None:
        """Nothing is in the tables that the model does not have: a deleted
        skill's files and attachments went with it, a deleted agent's
        attachments went with it and nobody else's did, an agent wears only
        its owner's skills in its own workspace, and no more than the limit."""
        held = sorted(self.skills.values(), key=lambda skill: skill.id)
        assert tuple(row[:5] for row in rows.skills) == tuple(
            (
                skill.id,
                self.workspaces[skill.workspace],
                self.users[skill.owner].id,
                skill.name,
                skill.description,
            )
            for skill in held
        ), "the skills in the table are not the model's"
        assert [row[:3] for row in rows.files] == sorted(
            (skill.id, self.workspaces[skill.workspace], path)
            for skill in held
            for path in ("SKILL.md", *(path for path, _ in skill.files))
        ), "the files in the table are not the model's"
        assert rows.worn == tuple(
            sorted(
                (
                    self.workspaces[AGENTS[agent].workspace],
                    self.agent_ids[agent],
                    skill,
                )
                for agent, skill in self.worn
            )
        ), "the attachments in the table are not the model's"
        assert rows.agents == tuple(
            sorted(self.agent_ids[agent] for agent in AGENTS if agent not in self.gone)
        ), "the agents in the table are not the model's"
        for agent, spec in AGENTS.items():
            wears = self._wears(agent)
            assert len(wears) <= LIMIT, f"{agent} wears more than the limit"
            for skill in wears:
                assert (skill.workspace, skill.owner) == (spec.workspace, spec.owner)

    def _each_persons_list_is_theirs(self) -> None:
        """Their own skills in the workspace they act in, and nobody else's:
        the administrator's list is hers alone, like anyone's."""
        for who in CALLERS:
            response = self._as(who, "GET", "/skills")
            self._answered(f"{who} lists skills", response, 200)
            got = sorted(
                (
                    row["slug"],
                    row["id"],
                    row["description"],
                    row["attached_agents_count"],
                    row["file_count"],
                )
                for row in response.json()
            )
            assert got == [
                (
                    skill.name,
                    skill.id,
                    skill.description,
                    len(self._wearers(skill.id)),
                    1 + len(skill.files),
                )
                for skill in self._library(who.workspace, who.person)
            ], f"{who}'s list: {response.text}"

    def _each_agent_wears_what_the_model_says(self) -> None:
        """As the agent's page lists them, and as its own `list_skills` does,
        with its owner's skills in its workspace beside them."""
        for agent, spec in AGENTS.items():
            if agent in self.gone:
                continue
            wears = self._wears(agent)
            page = self._as(
                Caller(spec.owner, spec.workspace),
                "GET",
                f"/agents/{self.agent_ids[agent]}/skills",
            )
            self._answered(f"{agent}'s page", page, 200)
            assert [(row["id"], row["slug"]) for row in page.json()] == [
                (skill.id, skill.name) for skill in wears
            ], f"{agent}'s page: {page.text}"

            answer, refused = self._tool(agent, "list_skills")
            assert answer is not None, f"{agent} lists its skills: {refused}"
            assert answer["library_visible"] is True, (
                f"{agent} lists its skills: {answer}"
            )
            assert sorted(
                (
                    row["name"],
                    row["id"],
                    row["description"],
                    row["source"],
                    tuple(row["files"]),
                )
                for row in answer["attached"]
            ) == [
                (
                    skill.name,
                    skill.id,
                    skill.description,
                    "library",
                    tuple(path for path, _ in skill.files),
                )
                for skill in wears
            ], f"{agent} lists what it wears: {answer}"
            assert sorted(
                (row["name"], row["id"], row["description"], row["attached"])
                for row in answer["library"]
            ) == [
                (skill.name, skill.id, skill.description, skill in wears)
                for skill in self._library(spec.workspace, spec.owner)
            ], f"{agent} lists its owner's skills: {answer}"

    async def _each_controller_is_handed_what_the_model_says(self) -> None:
        """Each machine's assignment holds its own agents, each with the
        skills it wears, as they are now, and no token of any other skill."""
        for (workspace, owner), controller in self.controllers.items():
            tenant_id = self.workspaces[workspace]
            with tenant_scope(tenant_id):
                async with self.factory() as session:
                    handed = await self.management.assignment(
                        session,
                        ControllerPrincipal(
                            controller_id=controller,
                            owner_id=self.users[owner].id,
                            tenant_id=tenant_id,
                            key_id=None,
                        ),
                    )
            its_agents = {
                self.agent_ids[agent]: agent
                for agent, spec in AGENTS.items()
                if (spec.workspace, spec.owner) == (workspace, owner)
                and agent not in self.gone
            }
            entries = {entry["agent_id"]: entry for entry in handed["agents"]}
            assert set(entries) == set(its_agents), f"{owner}'s machine: {handed}"
            for agent_id, agent in its_agents.items():
                delivered = entries[agent_id]["definition"].get("skills") or []
                wears = self._wears(agent)
                assert sorted(
                    (
                        entry["name"],
                        _shown(entry["content"]),
                        tuple(sorted((entry.get("files") or {}).items())),
                    )
                    for entry in delivered
                ) == [
                    (skill.name, (skill.name, skill.tokens), skill.files)
                    for skill in wears
                ], f"{agent} is delivered {delivered}"
                for skill in wears:
                    if skill.id in self.changed_while_worn:
                        self._count("a delivery after an edit")
        self.changed_while_worn.clear()


def machine_on(url: str) -> type[SkillsMachine]:
    """The machine, on the database at `url`."""
    return type("SkillsMachineOnPostgres", (SkillsMachine,), {"url": url})

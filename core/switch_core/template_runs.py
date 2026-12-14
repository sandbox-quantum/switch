"""Creating the agents a template describes, whole or not at all.

A template that creates agents creates managed agents: Switch registers each
and places it on one of the owner's machines, whose controller runs it. A run
is checked whole before anything exists: every machine can take its agent
now, every name is free, every connection the agents are to be granted is
the owner's to grant. Only then are the agents created, one after another,
with their addressing and connections, and the rooms after them. When
anything fails past that point (a machine drops between the check and the
create, a room cannot be made), the agents the run created are deleted again,
and the refusal says so.

Switch Console and an agent running a saved template both come through here,
with the agents already resolved to what each is (`NewAgentPlan`): the
Console from its form, the server from the document (`agent_templates`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

import anyio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from switch_core.addressing import AddressingRule, owner_only_policy
from switch_core.agent_refusals import AgentRefused
from switch_core.authz import Principal, can
from switch_core.bridges.agent.agent_change_requests import bypass_fields
from switch_core.bridges.agent.protocol.agent_core import VALID_AGENT_NAME_RE
from switch_core.bridges.agent.protocol.agent_detail import addressing_policy_for
from switch_core.bridges.agent.protocol.agent_management import (
    AgentManagementPort,
    AgentManagementRefused,
    CheckedPlacement,
    ManagedAgentChanges,
    NewManagedAgent,
)
from switch_core.connections.broker import CheckedGrant, ServiceBroker, ServiceError
from switch_core.db.audit import (
    AuditAction,
    escalation_details,
    record_audit_event,
    request_actor,
)
from switch_core.db.models import (
    Agent,
    AgentDefinition,
    TemplateInstall,
    TemplateInstallResource,
)
from switch_core.db.session_scope import tenant_session
from switch_core.room_service import FIXED_MEMBERSHIP
from switch_core.telemetry.buddies import BUDDY_KEY, BUDDY_TEMPLATE_ID, PersonsBuddy
from switch_core.template_skills import TemplateSkillSpec
from switch_core.working_directory import check_directory

if TYPE_CHECKING:
    from switch_core.bridges.agent.protocol.agent_core import AgentCore

logger = logging.getLogger(__name__)

AGENTS_DIR = "{$agents_dir}"

# How long a run waits, in all, for the clients of the agents it created to
# be taking events before it makes their rooms.
LISTEN_TIMEOUT_SECONDS = 30.0
_CLIENT_POLL_SECONDS = 0.1

# How long a buddy run waits for another run for the same person to finish:
# more than one run takes, agents' start included (`LISTEN_TIMEOUT_SECONDS`).
BUDDY_LOCK_WAIT_SECONDS = 2 * LISTEN_TIMEOUT_SECONDS
_BUDDY_LOCK_POLL_SECONDS = 0.25

# Releases still running after the task that started them was cancelled.
_releasing: set[asyncio.Task[None]] = set()

# How a template says who may address an agent, and the addressing choice
# each stands for.
TEMPLATE_ADDRESSING = {
    "owner": "owner_only",
    "owner-agents": "owner_and_owner_agents",
    "anyone": "anyone",
}


@dataclass(frozen=True)
class ConnectionPlan:
    """A connection an agent is to be granted: the owner's own connection to
    `service`. `repositories` (`owner/name`) is what a GitHub grant reaches;
    `access` is None for the level a new grant takes by default."""

    service: str
    access: Literal["read", "write"] | None
    repositories: list[str]


@dataclass(frozen=True)
class NewAgentPlan:
    """One agent a run creates, with every field resolved.

    `slot` is how the template names it, for messages. `machine` is the id or
    exact name of one of the owner's machines. `directory` may start with
    `{$agents_dir}`, the directory the machine keeps agents' workspaces in;
    None is the machine's own workspace for the agent. `addressing` is a
    template's word for it (`owner`, `owner-agents`, `anyone`).
    `can_manage_agents` turns on the agent's "can manage agents" capability;
    the run's owner owns every agent it creates, so it is theirs to give.
    """

    slot: str
    name: str
    description: str
    display_name: str | None
    icon_url: str | None
    instructions: str
    provider: str
    machine: str
    model: str | None
    advanced_config: dict[str, Any]
    isolation: str
    auto_mode: bool
    auto_approve: bool
    directory: str | None
    addressing: str
    can_manage_agents: bool
    connections: list[ConnectionPlan] = field(default_factory=list)
    # Rooms that already exist, by name, the agent is added to once created.
    joins: list[str] = field(default_factory=list)
    # Bypass came from the provider's default (Cursor, which has no automatic
    # review), not from the template asking for it.
    bypass_by_default: bool = False
    skills: tuple[dict[str, str], ...] = ()
    skill_specs: tuple[TemplateSkillSpec, ...] = ()


@dataclass(frozen=True)
class Problem:
    """Why one agent of the run cannot be created: its slot, a reason code
    (management's, the connection broker's, or this module's) and a sentence
    to relay."""

    slot: str
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"slot": self.slot, "code": self.code, "message": self.message}


class AgentsNotCreated(AgentRefused):
    """The run was refused before anything was created. `problems` lists
    every reason found, not just the first."""

    def __init__(self, problems: Sequence[Problem]) -> None:
        listed = "; ".join(f"{p.slot}: {p.message} ({p.code})" for p in problems)
        super().__init__("agents_not_created", f"Nothing was created. {listed}")
        self.problems = list(problems)


class RunUndone(AgentRefused):
    """Something failed after agents were created; they were deleted again.
    `left_behind` names any that could not be."""

    def __init__(self, message: str, left_behind: list[str]) -> None:
        super().__init__("run_undone", message)
        self.left_behind = left_behind


@dataclass(frozen=True)
class CheckedAgent:
    plan: NewAgentPlan
    placement: CheckedPlacement
    directory: str | None
    addressing_policy: dict[str, Any] | None
    grants: list[CheckedGrant]
    join_room_ids: list[str]


@dataclass(frozen=True)
class CreatedAgent:
    slot: str
    agent_id: str
    name: str
    machine: dict[str, str]
    # Its client was taking events before the rooms were made, so a kickoff
    # posted into them reaches it. False when it had not started in time.
    listening: bool


def _directory(
    plan: NewAgentPlan, placement: CheckedPlacement
) -> tuple[str | None, Problem | None]:
    """The directory to define the agent with: None for the machine's own
    workspace for it, a path otherwise."""
    if plan.directory is None or plan.directory == f"{AGENTS_DIR}/{plan.name}":
        return None, None
    if AGENTS_DIR not in plan.directory:
        return plan.directory, None
    if placement.workspaces_dir is None:
        return None, Problem(
            plan.slot,
            "directory_unknown",
            f"its directory starts with {AGENTS_DIR}, and machine "
            f"'{placement.machine_name}' has not reported where it keeps agents. "
            "Bring it online once, or give the directory as a full path.",
        )
    root = placement.workspaces_dir.rstrip("/\\")
    return plan.directory.replace(AGENTS_DIR, root), None


def asking_instead_of_default_bypass(
    plans: Sequence[NewAgentPlan],
) -> list[NewAgentPlan]:
    """The agents of a run an agent asks for, with bypass that came only from
    the provider's default (`bypass_by_default`) turned into asking for every
    action. An agent may not give another agent bypass without its owner
    (`owner_confirmation_problems`), and a provider's default is not the
    template asking for it, so such an agent asks rather than the run being
    refused. Its owner can turn bypass on themselves."""
    return [
        replace(plan, auto_mode=False, auto_approve=False, bypass_by_default=False)
        if plan.bypass_by_default
        else plan
        for plan in plans
    ]


def owner_confirmation_problems(plans: Sequence[NewAgentPlan]) -> list[Problem]:
    """The agents of a run that would get more than `create_agent` gives an
    agent without its owner: bypass mode on, or the provider's own permission
    mode set to bypass (`bypass_fields`), which its owner confirms; or "can
    manage agents", anyone allowed to address it, or a connection to one of
    the owner's services, which `create_agent` never gives. A run an agent
    asks for is refused for them rather than held, since its rooms are made
    with its agents; a person runs such a template themselves.

    A folder other than the machine's own workspace, which `create_agent`
    also holds, is not refused here: the machine runs an agent in one only
    once the person using it allows that, so a folder the person chose (the
    one switch-buddy passes when it runs a template for them, say) still works.
    Nor is an agent opened only to the rooms the run itself makes."""
    problems = []
    for plan in plans:
        held = []
        if bypass_fields(plan.auto_approve, plan.advanced_config):
            held.append("bypass mode on")
        if plan.can_manage_agents:
            held.append('"can manage agents"')
        if plan.addressing == "anyone":
            held.append("anyone allowed to address it")
        if plan.connections:
            held.append(
                "access to your owner's "
                + ", ".join(sorted({c.service for c in plan.connections}))
            )
        if held:
            problems.append(
                Problem(
                    plan.slot,
                    "needs_owner_confirmation",
                    f"it would be created with {', '.join(held)}, which your "
                    "owner has to confirm. Ask them to run the template "
                    "themselves; create_agent asks them to confirm bypass mode, "
                    "and gives none of the rest.",
                )
            )
    return problems


@asynccontextmanager
async def one_buddy_per_person(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    owner_id: str,
    template_id: str | None,
    plans: Sequence[NewAgentPlan],
) -> AsyncIterator[None]:
    """Around a run of `template_id` that creates `plans` for `owner_id`:
    a run of switch-buddy's template is refused (`buddy_exists`) when the
    owner already has a switch-buddy in the workspace, since each person has
    one. Any other run passes straight through.

    The buddy counted is one the owner's clients can find again
    (`_listed_buddy_of`), so a refusal always names an agent they list.

    The block is the whole run, up to and including recording its install,
    which is what marks the new agent as a buddy. The owner's buddy lock
    (`_BuddyLock`) is held for all of it, so of two runs at once (the
    dashboard and Switch Console both setting up the same person), the second
    waits for the first to finish and then finds its buddy. One that cannot
    take the lock within `BUDDY_LOCK_WAIT_SECONDS` is refused
    (`buddy_being_created`) rather than left waiting."""
    if template_id != BUDDY_TEMPLATE_ID or not plans:
        yield
        return
    lock = _BuddyLock(session_factory, f"switch-buddy:{tenant_id}:{owner_id}")
    try:
        if not await lock.acquire(BUDDY_LOCK_WAIT_SECONDS):
            raise AgentsNotCreated(
                [
                    Problem(
                        plan.slot,
                        "buddy_being_created",
                        "A switch-buddy is being created for this person right "
                        "now. Try again in a moment.",
                    )
                    for plan in plans
                ]
            )
        async with tenant_session(session_factory, tenant_id) as session:
            existing = await _listed_buddy_of(session, tenant_id, owner_id)
        if existing is not None:
            raise AgentsNotCreated(
                [
                    Problem(
                        plan.slot,
                        "buddy_exists",
                        "A switch-buddy already exists for this person in "
                        f"this workspace: '{existing.name}'. Each person has "
                        "one; use it rather than creating another.",
                    )
                    for plan in plans
                ]
            )
        yield
    finally:
        await lock.release()


async def _listed_buddy_of(
    session: AsyncSession, tenant_id: str, owner_id: str
) -> PersonsBuddy | None:
    """`owner_id`'s switch-buddy as their clients find it, the first one made
    when they have several, or None. Clients look for it among the managed
    agents listed for the owner (`ManagementService.list_managed_agents`:
    those with a definition the owner owns) and take the one switch-buddy's
    template created as its buddy. `telemetry.buddies.buddy_of` also counts
    an agent with no definition, which no client would ever find."""
    row = (
        await session.execute(
            select(Agent.id, Agent.name)
            .join(
                AgentDefinition,
                (AgentDefinition.agent_id == Agent.id)
                & (AgentDefinition.tenant_id == Agent.tenant_id),
            )
            .join(
                TemplateInstallResource,
                (TemplateInstallResource.agent_id == Agent.id)
                & (TemplateInstallResource.tenant_id == Agent.tenant_id),
            )
            .join(
                TemplateInstall,
                (TemplateInstall.id == TemplateInstallResource.install_id)
                & (TemplateInstall.tenant_id == TemplateInstallResource.tenant_id),
            )
            .where(
                Agent.tenant_id == tenant_id,
                AgentDefinition.owner_id == owner_id,
                TemplateInstall.template_id == BUDDY_TEMPLATE_ID,
                TemplateInstallResource.key == BUDDY_KEY,
            )
            .order_by(Agent.created_at, Agent.id)
            .limit(1)
        )
    ).first()
    return None if row is None else PersonsBuddy(agent_id=row.id, name=row.name)


class _BuddyLock:
    """A Postgres session-level advisory lock on `key`, on a pooled
    connection of its own, that never goes back to the pool still held.

    - The connection is in autocommit: the lock belongs to the session, not
      to a transaction, so none is held open for the length of the run, and
      `idle_in_transaction_session_timeout` cannot end the connection (and
      with it the lock) part way through.
    - It is taken with `pg_try_advisory_lock`, tried again until a deadline,
      so a waiting run neither hangs nor holds its connection indefinitely.
    - From the moment a try is sent the lock may be held, whether or not its
      answer arrives (the task can be cancelled while it is on the wire).
      Releasing then unlocks it, and the connection goes back to the pool
      only when Postgres confirms the unlock; otherwise it is invalidated
      (closed, never reused), which ends the backend and the lock with it.
    - Releasing runs in a task of its own, shielded, so a cancelled run (a
      client that disconnects) still releases fully, and it never raises: a
      failure is logged and the connection invalidated, so the run's own
      outcome stands.
    """

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], key: str
    ) -> None:
        self._session = session_factory()
        self._key = func.hashtextextended(key, 0)
        self._name = key
        self._connection: AsyncConnection | None = None
        self._maybe_held = False

    async def acquire(self, wait_seconds: float) -> bool:
        """Take the lock, waiting up to `wait_seconds` for it. Whether it was
        taken."""
        self._connection = await self._session.connection(
            execution_options={"isolation_level": "AUTOCOMMIT"}
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while True:
            self._maybe_held = True
            got = (
                await self._connection.execute(
                    select(func.pg_try_advisory_lock(self._key))
                )
            ).scalar()
            if got:
                return True
            self._maybe_held = False
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_BUDDY_LOCK_POLL_SECONDS)

    async def release(self) -> None:
        task = asyncio.ensure_future(self._release())
        _releasing.add(task)
        task.add_done_callback(_releasing.discard)
        await asyncio.shield(task)

    async def _release(self) -> None:
        try:
            if self._maybe_held and self._connection is not None:
                await self._unlock_or_invalidate(self._connection)
        finally:
            try:
                await self._session.close()
            except Exception:
                logger.error(
                    "Could not close the connection of lock %s",
                    self._name,
                    exc_info=True,
                )

    async def _unlock_or_invalidate(self, connection: AsyncConnection) -> None:
        try:
            unlocked = (
                await connection.execute(select(func.pg_advisory_unlock(self._key)))
            ).scalar()
        except Exception:
            logger.error(
                "Could not release lock %s, whose connection may have been lost "
                "(and the lock with it) before the run ended; closing the "
                "connection",
                self._name,
                exc_info=True,
            )
        else:
            if unlocked:
                return
            logger.warning(
                "Lock %s was not held when released; closing its connection "
                "in case it is",
                self._name,
            )
        try:
            await connection.invalidate()
        except Exception:
            logger.error(
                "Could not close the connection of lock %s", self._name, exc_info=True
            )


def pending_addressing(
    plans: Sequence[NewAgentPlan],
    owner_id: str,
    room_addressing: dict[str, list[str]],
) -> dict[str, tuple[dict[str, Any] | None, str]]:
    """Each agent the run would create, by name, with the addressing policy
    it would have and its owner: what the kickoff check reads for an agent
    that does not exist yet. An agent opened to the rooms the run creates is
    read as open: its kickoff is posted in one of them, and those rooms have
    no id yet to scope a rule to."""
    return {
        plan.name: (
            None
            if room_addressing.get(plan.name)
            else addressing_policy_for(TEMPLATE_ADDRESSING[plan.addressing]),
            owner_id,
        )
        for plan in plans
        if plan.addressing in TEMPLATE_ADDRESSING
    }


def opening_rooms_as_made(
    creator: TemplateAgents | None,
    tenant_id: str,
    created: Sequence[CreatedAgent],
    room_addressing: dict[str, list[str]],
) -> Callable[[str, str], Awaitable[None]] | None:
    """What provisioning calls as each room is made, before its kickoff:
    opens the run's agents to the rooms made so far (see
    `TemplateAgents.open_to_rooms`). None when no agent is opened to a room."""
    if creator is None or not room_addressing:
        return None
    made: dict[str, str] = {}

    async def room_made(name: str, room_id: str) -> None:
        made[name] = room_id
        await creator.open_to_rooms(
            tenant_id, created, room_addressing, dict(made), so_far=True
        )

    return room_made


def room_ids_of(result: dict[str, Any]) -> dict[str, str]:
    """The rooms a provisioning made, by name: one room's result or a
    group's."""
    if "rooms" in result:
        return {r["room_name"]: r["room_id"] for r in result["rooms"]}
    return {result["room_name"]: result["room_id"]}


class TemplateAgents:
    """Checks, creates and, when the run fails, deletes a run's agents, for
    one owner in one tenant."""

    def __init__(
        self,
        *,
        protocol: AgentCore,
        management: AgentManagementPort | None,
        broker: ServiceBroker | None,
        listen_timeout: float,
    ) -> None:
        self._protocol = protocol
        self._management = management
        self._broker = broker
        self._listen_timeout = listen_timeout

    async def check(
        self, tenant_id: str, owner_id: str, plans: Sequence[NewAgentPlan]
    ) -> list[CheckedAgent]:
        """Every agent checked, with nothing created; refused with every
        problem found when any is."""
        if not plans:
            return []
        if self._management is None:
            # Imported here, not at the top: `operations/__init__` loads
            # `agent_template_ops`, which needs this module's `agent_templates`
            # caller to have finished loading (an import cycle otherwise).
            from switch_core.bridges.agent.operations.agent_management import (
                management_off_reason,
            )

            off_reason = management_off_reason()
            raise AgentsNotCreated(
                [
                    Problem(plan.slot, "agent_management_off", off_reason)
                    for plan in plans
                ]
            )
        problems: list[Problem] = []
        names = [plan.name for plan in plans]
        async with tenant_session(self._protocol.session_factory, tenant_id) as session:
            taken = {
                agent.name
                for agent in await self._protocol.agent_store.get_by_names(
                    session, names
                )
            }
        seen: set[str] = set()
        checked: list[CheckedAgent] = []
        for plan in plans:
            if not VALID_AGENT_NAME_RE.match(plan.name):
                problems.append(
                    Problem(
                        plan.slot,
                        "invalid_name",
                        f"'{plan.name}' is not an agent name: use lowercase "
                        "letters, digits, '.', '-' and '_', starting with a "
                        "letter or digit.",
                    )
                )
                continue
            if plan.name in seen:
                problems.append(
                    Problem(
                        plan.slot,
                        "name_repeated",
                        f"the template creates two agents named '{plan.name}'.",
                    )
                )
                continue
            seen.add(plan.name)
            if plan.name in taken:
                problems.append(
                    Problem(
                        plan.slot,
                        "name_taken",
                        f"an agent named '{plan.name}' already exists. Choose "
                        "another name; nothing is renamed for you.",
                    )
                )
                continue
            if plan.addressing not in TEMPLATE_ADDRESSING:
                problems.append(
                    Problem(
                        plan.slot,
                        "invalid_addressing",
                        f"addressing '{plan.addressing}' is not one of "
                        f"{', '.join(TEMPLATE_ADDRESSING)}.",
                    )
                )
                continue
            # A directory under the machine's workspaces is only a path once
            # the check says where they are, so it is checked after that.
            written = (
                None
                if plan.directory is None or AGENTS_DIR in plan.directory
                else plan.directory
            )
            try:
                placement = await self._management.check_new_agent(
                    tenant_id, owner_id, self._spec(plan, plan.machine, written)
                )
            except AgentManagementRefused as refused:
                problems.append(
                    Problem(plan.slot, refused.code, _bare(str(refused), refused.code))
                )
                continue
            directory, problem = _directory(plan, placement)
            if problem is None and directory is not None:
                try:
                    check_directory(directory)
                except ValueError as invalid:
                    problem = Problem(plan.slot, "invalid_directory", str(invalid))
            if problem is not None:
                problems.append(problem)
                continue
            grants, grant_problems = await self._check_grants(tenant_id, owner_id, plan)
            problems.extend(grant_problems)
            join_room_ids, join_problems = await self._check_joins(
                tenant_id, owner_id, plan
            )
            problems.extend(join_problems)
            checked.append(
                CheckedAgent(
                    plan=plan,
                    placement=placement,
                    directory=directory,
                    addressing_policy=addressing_policy_for(
                        TEMPLATE_ADDRESSING[plan.addressing]
                    ),
                    grants=grants,
                    join_room_ids=join_room_ids,
                )
            )
        if problems:
            raise AgentsNotCreated(problems)
        return checked

    async def _check_joins(
        self, tenant_id: str, owner_id: str, plan: NewAgentPlan
    ) -> tuple[list[str], list[Problem]]:
        """The rooms the agent joins, by id: each must exist, be one the owner
        sees, and one the owner may add agents to, which a direct or group
        conversation is not (`require_membership_changeable_from_outside`)."""
        if not plan.joins:
            return [], []
        async with tenant_session(self._protocol.session_factory, tenant_id) as session:
            readable = await self._protocol.room_store.list_readable(
                session, Principal(owner_id, is_admin=False, is_operator=False)
            )
        ids: list[str] = []
        problems: list[Problem] = []
        for name in plan.joins:
            matches = [room for room in readable if room.name == name]
            if not matches:
                problems.append(
                    Problem(
                        plan.slot,
                        "join_unknown_room",
                        f"it joins {name}, and no room of that name is one you can see.",
                    )
                )
            elif len(matches) > 1:
                problems.append(
                    Problem(
                        plan.slot,
                        "join_ambiguous_room",
                        f"it joins {name}, and {len(matches)} rooms have that name.",
                    )
                )
            elif not can(
                Principal(owner_id, is_admin=False, is_operator=False),
                "write",
                matches[0],
            ):
                problems.append(
                    Problem(
                        plan.slot,
                        "join_not_allowed",
                        f"it joins {name}, and you may not add agents to that room.",
                    )
                )
            elif matches[0].channel_type in FIXED_MEMBERSHIP:
                problems.append(
                    Problem(
                        plan.slot,
                        "join_fixed_membership",
                        f"it joins {name}, a {matches[0].channel_type} conversation, "
                        "whose platform fixes who is in it.",
                    )
                )
            else:
                ids.append(matches[0].id)
        return ids, problems

    async def _check_grants(
        self, tenant_id: str, owner_id: str, plan: NewAgentPlan
    ) -> tuple[list[CheckedGrant], list[Problem]]:
        if not plan.connections:
            return [], []
        if self._broker is None:
            return [], [
                Problem(
                    plan.slot,
                    "connections_off",
                    "connectors are not turned on here, so it "
                    f"cannot be granted {', '.join(c.service for c in plan.connections)}.",
                )
            ]
        grants: list[CheckedGrant] = []
        problems: list[Problem] = []
        services = [c.service for c in plan.connections]
        for repeated in sorted({s for s in services if services.count(s) > 1}):
            problems.append(
                Problem(
                    plan.slot,
                    "connection_repeated",
                    f"it lists {repeated} twice; an agent has one grant per service.",
                )
            )
        for connection in plan.connections:
            async with tenant_session(
                self._protocol.session_factory, tenant_id
            ) as session:
                unavailable = await self._broker.availability(
                    session, connection.service
                )
                if unavailable is not None:
                    problems.append(
                        Problem(
                            plan.slot,
                            "connection_unavailable",
                            f"{connection.service}: {unavailable}",
                        )
                    )
                    continue
                try:
                    grants.append(
                        await self._broker.check_grant_terms(
                            session,
                            owner_id=owner_id,
                            service=connection.service,
                            access=connection.access,
                            repositories=connection.repositories,
                        )
                    )
                except ServiceError as error:
                    problems.append(
                        Problem(
                            plan.slot,
                            error.code,
                            f"{connection.service}: {error.message}",
                        )
                    )
        return grants, problems

    @staticmethod
    def _spec(
        plan: NewAgentPlan,
        machine: str,
        directory: str | None,
        *,
        start: bool = True,
    ) -> NewManagedAgent:
        return NewManagedAgent(
            name=plan.name,
            description=plan.description,
            display_name=plan.display_name,
            icon_url=plan.icon_url,
            machine=machine,
            provider=plan.provider,
            model=plan.model,
            advanced_config=plan.advanced_config,
            instructions=plan.instructions,
            directory=directory,
            auto_mode=plan.auto_mode,
            auto_approve=plan.auto_approve,
            isolation=plan.isolation,
            start=start,
            skills=plan.skills,
            from_template=True,
        )

    async def create(
        self,
        tenant_id: str,
        owner_id: str,
        checked: Sequence[CheckedAgent],
        *,
        after_create: Callable[[list[CreatedAgent]], Awaitable[None]] | None = None,
    ) -> list[CreatedAgent]:
        """Create the checked agents with their addressing and connections.
        When `after_create` is provided, agents are created stopped and started
        only after `after_create` succeeds so no session runs before skills are
        attached. On any failure or cancellation, created agents are undone."""
        if not checked:
            return []
        assert self._management is not None
        created: list[CreatedAgent] = []
        defer_start = after_create is not None
        for agent in checked:
            plan = agent.plan
            try:
                result = await self._management.create_agent(
                    tenant_id,
                    owner_id,
                    self._spec(
                        plan,
                        agent.placement.machine_id,
                        agent.directory,
                        start=not defer_start,
                    ),
                    self._protocol,
                )
                created.append(
                    CreatedAgent(
                        slot=plan.slot,
                        agent_id=result["agent_id"],
                        name=result["name"],
                        machine=dict(result["machine"]),
                        listening=False,
                    )
                )
                await self._finish(tenant_id, owner_id, result["agent_id"], agent)
                for room_id in agent.join_room_ids:
                    await self._protocol.room_service.add_agents_to_room(
                        room_id, agent_ids=[result["agent_id"]]
                    )
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    await self.undone(created, "the run was cancelled")
                raise
            except Exception as error:
                with anyio.CancelScope(shield=True):
                    undone = await self.undone(
                        created, f"creating {plan.name} failed: {_reason(error)}"
                    )
                raise undone from error
        if after_create is not None:
            try:
                await after_create(created)
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    await self.undone(created, "the run was cancelled")
                raise
            except Exception as error:
                with anyio.CancelScope(shield=True):
                    undone = await self.undone(
                        created, f"attaching skills failed: {_reason(error)}"
                    )
                raise undone from error
            try:
                for created_agent in created:
                    await self._management.update_managed_agent(
                        tenant_id,
                        owner_id,
                        created_agent.agent_id,
                        ManagedAgentChanges(
                            provider=None,
                            model=None,
                            advanced_config=None,
                            instructions=None,
                            auto_mode=None,
                            auto_approve=None,
                            directory=None,
                            isolation=None,
                            machine=None,
                            desired_state="running",
                        ),
                        self._protocol,
                    )
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    await self.undone(created, "the run was cancelled")
                raise
            except Exception as error:
                with anyio.CancelScope(shield=True):
                    undone = await self.undone(
                        created, f"starting agents failed: {_reason(error)}"
                    )
                raise undone from error
        try:
            return await self._listening(tenant_id, created)
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True):
                await self.undone(created, "the run was cancelled")
            raise
        except Exception as error:
            with anyio.CancelScope(shield=True):
                undone = await self.undone(
                    created, f"waiting for agents failed: {_reason(error)}"
                )
            raise undone from error

    async def _listening(
        self, tenant_id: str, created: list[CreatedAgent]
    ) -> list[CreatedAgent]:
        """Wait, up to the listen timeout in all, for each new agent's client
        to be taking events, so the kickoff posted the moment the room is made
        reaches an agent created a moment before. An agent's client is taking
        events as soon as it exists (`AgentActor.wait_receiving`): the rows of
        its rooms are decided for it as they are written."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._listen_timeout
        out: list[CreatedAgent] = []
        for agent in created:
            actor = self._protocol.client_lifecycle.get_tenant_agent(
                agent.agent_id, tenant_id
            )
            while actor is None and loop.time() < deadline:
                await asyncio.sleep(_CLIENT_POLL_SECONDS)
                actor = self._protocol.client_lifecycle.get_tenant_agent(
                    agent.agent_id, tenant_id
                )
            listening = actor is not None and await actor.wait_receiving(
                max(0.0, deadline - loop.time())
            )
            if not listening:
                logger.warning(
                    "New agent %s (%s) was not taking events within %ss of being "
                    "created; a kickoff posted now may not reach it",
                    agent.name,
                    agent.agent_id,
                    self._listen_timeout,
                )
            out.append(replace(agent, listening=listening))
        return out

    async def _finish(
        self, tenant_id: str, owner_id: str, agent_id: str, agent: CheckedAgent
    ) -> None:
        """Set what creating the managed agent does not: who may address it,
        whether it can manage agents, and the connections it is granted."""
        async with tenant_session(self._protocol.session_factory, tenant_id) as session:
            await self._protocol.agent_store.update(
                session,
                agent_id,
                addressing_policy=agent.addressing_policy,
                can_manage_agents=agent.plan.can_manage_agents,
            )
            if agent.plan.can_manage_agents:
                actor_user_id, acting_agent_id = request_actor()
                await record_audit_event(
                    session,
                    tenant_id=tenant_id,
                    actor_user_id=owner_id,
                    action=AuditAction.AGENT_MANAGEMENT_GRANTED,
                    target_type="agent",
                    target_id=agent_id,
                    details={
                        "agent_name": agent.plan.name,
                        "via": "template",
                        **escalation_details(
                            owner_id=owner_id,
                            actor_user_id=actor_user_id,
                            acting_agent_id=acting_agent_id,
                        ),
                    },
                )
            await session.commit()
        if not agent.grants:
            return
        assert self._broker is not None
        for grant in agent.grants:
            async with tenant_session(
                self._protocol.session_factory, tenant_id
            ) as session:
                row = await session.get(Agent, agent_id)
                if row is None:
                    raise RuntimeError(f"agent {agent_id} vanished while being created")
                _, warning = await self._broker.set_grant(
                    session,
                    agent=row,
                    actor_id=owner_id,
                    service=grant.service,
                    access=grant.access,
                    tool_mode=None,
                    tools=None,
                    resources=grant.resources,
                )
                if warning:
                    logger.warning(
                        "Granting %s to new agent %s: %s",
                        grant.service,
                        agent_id,
                        warning,
                    )

    async def open_to_rooms(
        self,
        tenant_id: str,
        created: Sequence[CreatedAgent],
        room_addressing: dict[str, list[str]],
        room_ids: dict[str, str],
        *,
        so_far: bool = False,
    ) -> None:
        """Let anyone in the named rooms address the agents opened to them,
        once those rooms exist, on top of their owner.

        With ``so_far``, the rooms made so far: called as each room is made,
        before its kickoff is posted, so the kickoff reaches the agents it
        mentions. An agent is opened to those of its rooms that exist, and a
        room still to come is not an error. Without it, every room named must
        exist."""
        for agent in created:
            rooms = room_addressing.get(agent.name)
            if not rooms:
                continue
            missing = [r for r in rooms if r not in room_ids]
            if missing and not so_far:
                raise RuntimeError(
                    f"{agent.name} is opened to {', '.join(missing)}, which "
                    "the run did not create"
                )
            made = [room_ids[r] for r in rooms if r in room_ids]
            if not made:
                continue
            policy = owner_only_policy([])
            policy.rules.append(AddressingRule(rooms=made))
            async with tenant_session(
                self._protocol.session_factory, tenant_id
            ) as session:
                await self._protocol.agent_store.update(
                    session, agent.agent_id, addressing_policy=policy.model_dump()
                )
                await session.commit()

    async def undone(self, created: Sequence[CreatedAgent], what: str) -> RunUndone:
        """Delete the agents a run created, and the refusal saying so. An
        agent that cannot be deleted is named, never passed over."""
        left_behind: list[str] = []
        for agent in reversed(created):
            try:
                await self._protocol.delete_agent(agent_id=agent.agent_id)
            except Exception:
                logger.exception(
                    "Could not delete agent %s (%s) while undoing a template run",
                    agent.name,
                    agent.agent_id,
                )
                left_behind.append(agent.name)
        removed = [a.name for a in created if a.name not in left_behind]
        message = f"Nothing was kept: {what.rstrip('.')}."
        if removed:
            message += (
                f" The agents this run had created ({', '.join(removed)}) were deleted."
            )
        if left_behind:
            message += (
                f" {', '.join(left_behind)} could not be deleted and still "
                "exist; delete them in Switch Console."
            )
        return RunUndone(message, left_behind)


def _bare(message: str, code: str) -> str:
    """Management's sentence without what the run's own refusal says around
    it: its "Nothing was created:" opening and its trailing reason code."""
    for opening in ("Nothing was created: ", "Nothing was created. "):
        if message.startswith(opening):
            message = message[len(opening) :]
    for ending in (f" ({code}).", f" ({code})"):
        if message.endswith(ending):
            message = message[: -len(ending)]
    return message.rstrip(".")


async def undo_template_run(
    creator: TemplateAgents | None,
    created: Sequence[CreatedAgent],
    what: str,
    *,
    undo_skills: Callable[[], Awaitable[None]] | None = None,
) -> RunUndone | None:
    """Undo created agents first, then unused newly created Library skills,
    shielded against repeated cancellation (including anyio cancel scopes)."""
    undone: RunUndone | None = None
    with anyio.CancelScope(shield=True):
        if creator is not None and created:
            undone = await creator.undone(created, what)
        if undo_skills is not None:
            await undo_skills()
    return undone


def _reason(error: Exception) -> str:
    if isinstance(error, ServiceError):
        return error.message.rstrip(".")
    if isinstance(error, (AgentManagementRefused, ValueError)):
        return (str(error) or type(error).__name__).rstrip(".")
    msg = getattr(error, "message", None)
    if isinstance(msg, str) and type(error).__module__.startswith(
        "switch_core.management."
    ):
        return msg.rstrip(".")
    logger.warning("Template run step failed: %s", error, exc_info=True)
    return "an unexpected error occurred"

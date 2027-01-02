from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, cast
from uuid import uuid4

from sqlalchemy import delete, func, literal_column, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.id_lists import any_of
from switch_core.db.models import (
    AgentControllerEnrollmentCode,
    AgentDefinition,
    CloudMachine,
    HostedMigration,
    HostedPoolBox,
    MachineWorkspace,
    ServerAuditEvent,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.tenant_lookup import tenants_of_cloud_machine
from switch_core.tenant_context import no_tenant, tenant_scope

MACHINE_CONNECT_TIMEOUT = timedelta(minutes=10)
MACHINE_NEEDS_ATTENTION = (
    "Your cloud machine needs attention. Retry it in Switch Console."
)
MACHINE_NEEDS_ADMIN = (
    "Your cloud machine needs attention. Contact your server administrator."
)
MACHINES_FULL = "Every Switch Cloud machine on this server is in use. Try again later."
WORKSPACE_MACHINES_FULL = (
    "Every cloud machine this workspace may have is in use. Try again later, "
    "or ask your administrator."
)
PERSON_BOXES_FULL = "person_boxes_full"
MACHINE_SUSPENDED = (
    "This account is suspended. Contact your workspace admin or the server's operator."
)
MACHINE_STOPPED_BY_ADMIN = (
    "Your cloud machine was stopped by a server administrator. Contact them to "
    "have it released."
)
MACHINE_BEING_REMOVED = (
    "Your previous cloud machine is being removed. Try again in a minute."
)
#: How many workspaces one v1 machine serves: each runs its own agent
#: controller. A box serves one.
logger = logging.getLogger(__name__)

MAX_MACHINE_WORKSPACES = 8
#: The room-facing words for an operator's pause and an admin's turn-off.
#: Fixed text, never anything from the request.
MACHINE_PAUSED = "Your hosted agents are paused by Switch. Contact your admin."
#: While the account's deletion (or test-account reset) tears its machines
#: down: fixed text, as above.
MACHINE_ACCOUNT_DELETING = (
    "Your account is being deleted, so it can't get a cloud box. "
    "Finish deleting it, or ask your admin."
)
MACHINE_TURNED_OFF = (
    "Hosted agents are turned off for you in this workspace. "
    "Ask your admin to turn them on."
)
#: While an operator moves the person's v1 machine to a v2 box (the
#: migration's freeze): fixed text, as above.
MACHINE_MIGRATING = (
    "Your hosted agents are being moved to a new machine. They'll be back shortly."
)
MACHINE_WORKSPACES_FULL = (
    "Your cloud machine already serves the most workspaces it can. Remove it "
    "from one of them to add it here."
)


# What a claim changed, the first of these that applies when it does two at
# once: a machine made for the owner, the owner's machine joining another
# workspace, a machine kept after its agents left running again, or a stopped
# machine started.
ClaimChange = Literal["new", "joined_workspace", "unretained", "restarted"]


@dataclass(frozen=True)
class Claimed:
    """The owner's machine as a claim left it, serving the bound workspace.
    `change` is None when the claim only marked a running machine active."""

    machine: CloudMachine
    workspace: MachineWorkspace
    change: ClaimChange | None
    # A new machine that took a warm pool box (its id is the pool box's).
    from_pool: bool = False
    # A cleaned-up row brought back (`_revive`), which never takes a pool box.
    revived: bool = False


# No box removal was ever claimed for the machine (`visibility.box_removal`).
_NO_REMOVAL_CLAIMED = ~(
    select(ServerAuditEvent.id)
    .where(
        ServerAuditEvent.action == ServerAuditAction.HOSTED_BOX_REMOVAL_CLAIMED.value,
        # Written as the removal index's own expression, so it's used.
        ServerAuditEvent.details.op("->>")(literal_column("'machine_id'"))
        == CloudMachine.id,
    )
    .exists()
)


def _revivable_here(tenant_id: str) -> tuple:
    """The revival filter for a workspace: a box that was this workspace's,
    or a row from before boxes had a workspace (a v1 machine, or an older
    box), which `_revive` brings back only if this was the one workspace it
    served."""
    return ((CloudMachine.tenant_id == tenant_id) | CloudMachine.tenant_id.is_(None),)


def _not_removed() -> tuple:
    """The revival filter for a box removal."""
    return (_NO_REMOVAL_CLAIMED,)


# Where a new box's heartbeat says whether its first start took a warm pool
# box (True) or was made from scratch (False), for the owner's `start`.
FROM_POOL_KEY = "from_pool"


# A machine whose warm pool bind failed (`box_provision.fail_bind`): deleted at
# once, never revived, so the person's next click gets a new machine.
BIND_FAILED = "bind_failed"


# The warm pool's pick inside a claim (`box_provision.claim_pool_box`): given
# the claim's session, the owner and the time, the id of a pool box it claimed
# for them (the new machine's id), or None for a box made from scratch.
PoolPick = Callable[[AsyncSession, str, datetime], Awaitable[str | None]]


class CloudMachineConflict(Exception):
    """A machine cannot take the requested change; the message is the 409 detail."""


class PersonBoxesFull(CloudMachineConflict):
    """The owner already has `limit` live boxes, one in each of that many
    workspaces: the most one person may have (`hosted_boxes_per_person`)."""

    code = PERSON_BOXES_FULL

    def __init__(self, limit: int) -> None:
        super().__init__(
            f"You have a cloud box in {limit} workspaces, which is the most you can "
            "have. To use Switch Cloud here, leave a workspace you no longer need, "
            "or contact us to raise your limit."
        )
        self.limit = limit


class ServesSeveralWorkspaces(CloudMachineConflict):
    """A v1 machine can't become a box: it serves more than one workspace its
    owner is a member of, and a box serves one."""


async def _advisory_lock(session: AsyncSession, key: str) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": key},
    )


async def lock_claims(session: AsyncSession) -> None:
    """The server-wide lock taken before claiming a machine or joining one."""
    await _advisory_lock(session, "cloud-machine-claims")


async def lock_machine(session: AsyncSession, machine_id: str) -> None:
    """The per-machine lock, taken after the claims lock."""
    await _advisory_lock(session, f"cloud-machine:{machine_id}")


@dataclass(frozen=True)
class WorkspaceOnMachine:
    """What one workspace runs on a machine, as read with that workspace bound."""

    tenant_id: str
    id: str
    controller_id: str | None
    agent_count: int


async def workspaces_on(
    factory: async_sessionmaker[AsyncSession],
    machine_id: str,
    *,
    every_row: bool = False,
) -> list[WorkspaceOnMachine]:
    """Every workspace the machine serves, oldest first: each read on a
    session of its own with that workspace bound, since the machine belongs
    to none of them. A box serves only its own workspace (`workspace_on`);
    `every_row` lists any other workspace's row left on it too, for a caller
    revoking or tearing down whatever the box holds."""
    found = []
    for tenant_id in await tenants_of_cloud_machine(factory, machine_id):
        with tenant_scope(tenant_id):
            async with factory() as session:
                workspace = (
                    await _workspace_row(session, machine_id)
                    if every_row
                    else await workspace_on(session, machine_id)
                )
                if workspace is None:
                    continue
                found.append(
                    WorkspaceOnMachine(
                        tenant_id=tenant_id,
                        id=workspace.id,
                        controller_id=workspace.controller_id,
                        agent_count=len(
                            await managed_agent_ids(session, workspace.controller_id)
                        ),
                    )
                )
    return found


async def workspaces_on_many(
    factory: async_sessionmaker[AsyncSession], machine_ids: Collection[str]
) -> dict[str, list[WorkspaceOnMachine]]:
    """`workspaces_on` for many machines at once, by machine id: every
    machine asked about is a key, one serving no workspace with an empty
    list. A box serves only its own workspace (`tenant_id`), read off the
    global machine rows in one statement; only a machine that names none (a
    v1 machine) asks `tenants_of_cloud_machine`. Each workspace is then bound
    once, and its rows on all of the machines read in one statement, with
    the managed agents placed on each row's controller counted in it. So a
    pass costs a statement per workspace: with a workspace to each box, one
    a box, the most row-level security allows a read that spans them."""
    found: dict[str, list[tuple[datetime, str, WorkspaceOnMachine]]] = {
        machine_id: [] for machine_id in machine_ids
    }
    if not found:
        return {}
    with no_tenant():
        async with factory() as session:
            machines = (
                await session.execute(
                    select(
                        CloudMachine.id, CloudMachine.backend, CloudMachine.tenant_id
                    ).where(any_of(CloudMachine.id, list(found)))
                )
            ).all()
            await session.commit()
    tenants: set[str] = set()
    named = {machine_id for machine_id, _, _ in machines}
    for machine_id, backend, own in machines:
        if backend == "box" and own is not None:
            tenants.add(own)
        else:
            tenants.update(await tenants_of_cloud_machine(factory, machine_id))
    for machine_id in found.keys() - named:
        tenants.update(await tenants_of_cloud_machine(factory, machine_id))
    for tenant_id in sorted(tenants):
        agents = (
            select(func.count())
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.controller_id == MachineWorkspace.controller_id,
            )
            .correlate(MachineWorkspace)
            .scalar_subquery()
        )
        with tenant_scope(tenant_id):
            async with factory() as session:
                rows = (
                    await session.execute(
                        select(
                            MachineWorkspace.machine_id,
                            MachineWorkspace.id,
                            MachineWorkspace.controller_id,
                            MachineWorkspace.created_at,
                            CloudMachine.backend,
                            CloudMachine.tenant_id,
                            agents,
                        )
                        .select_from(MachineWorkspace)
                        .outerjoin(
                            CloudMachine, CloudMachine.id == MachineWorkspace.machine_id
                        )
                        .where(
                            MachineWorkspace.tenant_id == tenant_id,
                            any_of(MachineWorkspace.machine_id, list(found)),
                        )
                    )
                ).all()
                await session.commit()
        for machine_id, row_id, controller_id, created_at, backend, own, count in rows:
            # A box serves only its own workspace, as `workspace_on` says.
            if backend == "box" and own not in (None, tenant_id):
                continue
            found[machine_id].append(
                (
                    created_at,
                    tenant_id,
                    WorkspaceOnMachine(
                        tenant_id=tenant_id,
                        id=row_id,
                        controller_id=controller_id,
                        agent_count=count,
                    ),
                )
            )
    return {
        machine_id: [
            workspace for _, _, workspace in sorted(served, key=lambda s: s[:2])
        ]
        for machine_id, served in found.items()
    }


def tenants_known(machine: CloudMachine) -> list[str] | None:
    """The workspaces a machine can serve, from its row alone: a box serves
    only its own (`tenant_id`), so `workspaces_on` would find no other.
    None for a v1 machine, or a box from before boxes named one, whose
    workspaces only the lookup knows."""
    if machine.backend == "box" and machine.tenant_id is not None:
        return [machine.tenant_id]
    return None


async def workspaces_of(
    factory: async_sessionmaker[AsyncSession], machine: CloudMachine
) -> list[WorkspaceOnMachine]:
    """`workspaces_on` for a machine row in hand (read under its lock, say):
    one statement a workspace, its row and its agent count together, and no
    lookup for a box, whose workspace its row names (`tenants_known`)."""
    tenant_ids = tenants_known(machine)
    if tenant_ids is None:
        tenant_ids = await tenants_of_cloud_machine(factory, machine.id)
    found = []
    for tenant_id in tenant_ids:
        agents = (
            select(func.count())
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.controller_id == MachineWorkspace.controller_id,
            )
            .correlate(MachineWorkspace)
            .scalar_subquery()
        )
        with tenant_scope(tenant_id):
            async with factory() as session:
                row = (
                    await session.execute(
                        select(
                            MachineWorkspace.id, MachineWorkspace.controller_id, agents
                        ).where(
                            MachineWorkspace.tenant_id == tenant_id,
                            MachineWorkspace.machine_id == machine.id,
                        )
                    )
                ).first()
                await session.commit()
        if row is not None:
            found.append(
                WorkspaceOnMachine(
                    tenant_id=tenant_id,
                    id=row[0],
                    controller_id=row[1],
                    agent_count=row[2],
                )
            )
    return found


async def member_workspaces(
    factory: async_sessionmaker[AsyncSession], machine_id: str, owner_id: str
) -> list[str]:
    """The workspaces the machine serves where its owner is still a member:
    the ones whose rows `_forget_controllers` keeps."""
    found = []
    for tenant_id in await tenants_of_cloud_machine(factory, machine_id):
        async with tenant_session(factory, tenant_id) as scoped:
            if await scoped.get(TenantMember, (tenant_id, owner_id)) is not None:
                found.append(tenant_id)
    return found


def serves_workspace(machine: CloudMachine, tenant_id: str) -> bool:
    """Whether the machine may be reached from `tenant_id`: a v1 machine
    through any of its rows, a box only from its own workspace (or, with no
    workspace named, as before). Every path that finds a machine through a
    `machine_workspaces` row asks this."""
    return machine.backend != "box" or machine.tenant_id in (None, tenant_id)


async def _workspace_row(
    session: AsyncSession, machine_id: str
) -> MachineWorkspace | None:
    """The bound workspace's row on the machine, whether or not the machine
    serves that workspace now."""
    return cast(
        MachineWorkspace | None,
        await session.scalar(
            select(MachineWorkspace).where(
                MachineWorkspace.tenant_id == require_tenant_id(),
                MachineWorkspace.machine_id == machine_id,
            )
        ),
    )


async def workspace_on(
    session: AsyncSession, machine_id: str
) -> MachineWorkspace | None:
    """The bound workspace's row on the machine, None when the machine does not
    serve it. A box serves only its own workspace (`tenant_id`): another
    workspace's row left on it (an older box that served two) is treated as
    not there, so nothing in that workspace reaches the box through it."""
    tenant_id = require_tenant_id()
    owner = await session.execute(
        select(CloudMachine.backend, CloudMachine.tenant_id).where(
            CloudMachine.id == machine_id
        )
    )
    found = owner.first()
    if (
        found is not None
        and found.backend == "box"
        and found.tenant_id
        not in (
            None,
            tenant_id,
        )
    ):
        return None
    return cast(
        MachineWorkspace | None,
        await session.scalar(
            select(MachineWorkspace).where(
                MachineWorkspace.tenant_id == tenant_id,
                MachineWorkspace.machine_id == machine_id,
            )
        ),
    )


async def machines_of_controllers(
    session: AsyncSession, tenant_id: str, controller_ids: list[str]
) -> dict[str, tuple[CloudMachine, MachineWorkspace]]:
    """The live machine each of `controller_ids` runs on for the bound
    workspace `tenant_id`, with the workspace's row on it, in one statement.
    A controller on no machine that serves the workspace is left out."""
    if not controller_ids:
        return {}
    rows = await session.execute(
        select(MachineWorkspace, CloudMachine)
        .join(CloudMachine, CloudMachine.id == MachineWorkspace.machine_id)
        .where(
            MachineWorkspace.tenant_id == tenant_id,
            MachineWorkspace.controller_id.in_(controller_ids),
            CloudMachine.state != "deleted",
        )
    )
    return {
        workspace.controller_id: (machine, workspace)
        for workspace, machine in rows.tuples()
        if workspace.controller_id is not None and serves_workspace(machine, tenant_id)
    }


async def managed_agent_ids(
    session: AsyncSession, controller_id: str | None
) -> list[str]:
    """The bound workspace's managed agents placed on `controller_id`."""
    if controller_id is None:
        return []
    return list(
        await session.scalars(
            select(AgentDefinition.agent_id)
            .where(
                AgentDefinition.tenant_id == require_tenant_id(),
                AgentDefinition.controller_id == controller_id,
            )
            .order_by(AgentDefinition.agent_id)
        )
    )


#: How often onboarding activity moves a box's idle clock: a screen polling
#: every few seconds writes at most once a minute.
ONBOARDING_ACTIVITY_EVERY = timedelta(seconds=60)


async def note_onboarding_activity(
    session: AsyncSession,
    machine: CloudMachine,
    workspace: MachineWorkspace,
    now: datetime,
) -> bool:
    """Its owner setting up counts as activity: for a running box with no
    managed agent yet in the bound workspace, the idle clock (`active_at`)
    moves to now. Boxes with agents are left to their sessions and messages,
    so a screen left open never keeps one awake. Returns whether it moved;
    the caller commits."""
    if (
        machine.backend != "box"
        or machine.desired_state != "running"
        or now - machine.active_at < ONBOARDING_ACTIVITY_EVERY
        or await managed_agent_ids(session, workspace.controller_id)
    ):
        return False
    # One column, by statement: no lock needed (the sweep reads it under the
    # machine's lock and only ever finds it later).
    await session.execute(
        update(CloudMachine)
        .where(CloudMachine.id == machine.id, CloudMachine.active_at < now)
        .values(active_at=now)
    )
    machine.active_at = now
    return True


def idle_sleeping(machine: CloudMachine) -> bool:
    return machine.desired_state == "stopped" and machine.stop_reason == "idle"


def owner_stopped(machine: CloudMachine) -> bool:
    return machine.desired_state == "stopped" and machine.stop_reason == "owner"


def admin_stopped(machine: CloudMachine) -> bool:
    """Whether a server administrator holds the machine stopped: neither its
    owner nor Switch may start it until they release it."""
    return machine.stop_reason == "admin"


def machine_starting(machine: CloudMachine) -> bool:
    return machine.desired_state == "running" and machine.state in {
        "queued",
        "provisioning",
        "stopping",
        "stopped",
        "retained",
    }


def retention_expired(machine: CloudMachine, now: datetime) -> bool:
    return (
        machine.desired_state == "retained"
        and machine.retain_until is not None
        and machine.retain_until <= now
    )


async def owner_paused(session: AsyncSession, owner_id: str) -> bool:
    """Whether a Switch operator has paused this user. The mark
    is on the user, so it holds with no box, and through a box being replaced."""
    paused_at = await session.scalar(
        select(User.hosted_paused_at).where(User.id == owner_id)
    )
    return paused_at is not None


async def owner_turned_off(
    session: AsyncSession, tenant_id: str, owner_id: str
) -> bool:
    """Whether a workspace administrator has turned hosted agents off for this
    person in `tenant_id` (`tenant_members.hosted_enabled`)."""
    enabled = await session.scalar(
        select(TenantMember.hosted_enabled).where(
            TenantMember.tenant_id == tenant_id,
            TenantMember.user_id == owner_id,
        )
    )
    return enabled is False


async def capacity_used(session: AsyncSession) -> int:
    """What counts towards `hosted_launch_capacity`: live boxes, and the warm
    pool's requested and waiting boxes (a claimed one is its machine's). v1
    machines don't count: they're frozen, and the capacity is for boxes. Read
    under `lock_claims` by everything that adds a box: a claim and a pool
    refill."""
    live = await session.scalar(
        select(func.count())
        .select_from(CloudMachine)
        .where(CloudMachine.state != "deleted", CloudMachine.backend == "box")
    )
    pooled = await session.scalar(
        select(func.count())
        .select_from(HostedPoolBox)
        .where(HostedPoolBox.state.in_(["requested", "waiting"]))
    )
    return (live or 0) + (pooled or 0)


async def _refuse_if_person_full(
    session: AsyncSession, owner_id: str, per_person: int
) -> None:
    """Refuse a claim for a new box when the owner already has `per_person`
    live boxes, across every workspace (0: no limit). Called only where a box
    would be made or revived for a workspace the owner has none in. Under the
    caller's `lock_claims`."""
    if per_person <= 0:
        return
    boxes = await session.scalar(
        select(func.count())
        .select_from(CloudMachine)
        .where(
            CloudMachine.owner_id == owner_id,
            CloudMachine.state != "deleted",
            CloudMachine.backend == "box",
        )
    )
    if (boxes or 0) >= per_person:
        from switch_core.observability.hosted import record_claim_refused

        logger.warning(
            "A cloud box claim was refused: the person has %d live boxes, the "
            "per-person limit.",
            boxes,
        )
        record_claim_refused("person_full")
        raise PersonBoxesFull(per_person)


class VmRowRefused(RuntimeError):
    """A claim tried to make or revive a v1 machine, which nothing may."""


def _only_boxes(machine: CloudMachine) -> None:
    """Hosted agents v1 is frozen: its machines keep running, but no claim
    makes a new one or revives a deleted one. Every machine a claim writes is
    a box; anything else is a bug, refused before it reaches the database.

    The one exception anywhere is `flip_back`, the migration's operator-only,
    audited rollback: it puts a migrated person's own machine back on their own
    retained v1 disk, and never makes a fresh one. `test_box_cluster` pins that
    no other code writes a `vm` machine."""
    if machine.backend != "box":
        raise VmRowRefused(
            f"A claim may only make a box, not a {machine.backend!r} machine."
        )


async def _refuse_if_workspace_full(session: AsyncSession, per_workspace: int) -> None:
    """Refuse a claim when the bound workspace already has `per_workspace`
    live boxes (0: no limit): boxes whose `tenant_id` is it, so a person's
    boxes in other workspaces never count here. v1 machines aren't counted:
    they're frozen, and no new one is made. Under the caller's `lock_claims`."""
    if per_workspace <= 0:
        return
    serving = await session.scalar(
        select(func.count())
        .select_from(CloudMachine)
        .where(
            CloudMachine.tenant_id == require_tenant_id(),
            CloudMachine.state != "deleted",
            CloudMachine.backend == "box",
        )
    )
    if (serving or 0) >= per_workspace:
        from switch_core.observability.hosted import record_claim_refused

        logger.warning(
            "A cloud machine claim was refused: workspace %s has %d live machines, "
            "its per-workspace limit.",
            _keyed_workspace(require_tenant_id()) or "(no keyed-id key)",
            serving,
        )
        record_claim_refused("workspace_full")
        raise CloudMachineConflict(WORKSPACE_MACHINES_FULL)


#: The steps a move has finished at: anything else is a move under way.
MOVE_FINISHED = frozenset({"done", "rolled_back", "cleaned"})
#: The steps at which the move holds the machine stopped (`migration`): the v1
#: machine frozen, or the box held for the copy.
MOVE_HOLD_STEPS = frozenset(
    {"freezing", "frozen", "snapshot", "holding", "held", "copy_failed", "copied"}
)


async def owner_moving(session: AsyncSession, owner_id: str) -> bool:
    """Whether an operator is moving this person's machine to a box: a move
    started and not yet done, rolled back or cleaned up. Their machine takes no
    new workspace until it ends, whatever its stop reason at the moment (the
    box runs unheld for its first start)."""
    step = await session.scalar(
        select(HostedMigration.step).where(HostedMigration.owner_id == owner_id)
    )
    return step is not None and step not in MOVE_FINISHED


async def move_holds(session: AsyncSession, owner_id: str) -> bool:
    """Whether this person's move is at a step where it holds their machine
    stopped (`MOVE_HOLD_STEPS`)."""
    step = await session.scalar(
        select(HostedMigration.step).where(HostedMigration.owner_id == owner_id)
    )
    return step in MOVE_HOLD_STEPS


async def owner_deleting(session: AsyncSession, owner_id: str) -> bool:
    """Whether the owner's account is being deleted or reset: its machines
    are being torn down (`users.hosted_deleting_at`), and no claim makes or
    revives one for it."""
    deleting_at = await session.scalar(
        select(User.hosted_deleting_at).where(User.id == owner_id)
    )
    return deleting_at is not None


async def refuse_if_deleting(session: AsyncSession, owner_id: str) -> None:
    """The hold on an account being deleted or reset: nothing is claimed,
    revived or handed back for it. `claim` asks it, so no path gets past;
    `ensure_machine` asks it first too, so it doesn't hand back the box being
    torn down as it is."""
    if await owner_deleting(session, owner_id):
        raise CloudMachineConflict(MACHINE_ACCOUNT_DELETING)


async def owner_suspended(session: AsyncSession, owner_id: str) -> bool:
    """Whether the owner's account is suspended (`accounts/suspension.py`):
    their box is stopped as `suspended` and nothing starts, wakes or
    reconnects it until the suspension is lifted."""
    suspended_at = await session.scalar(
        select(User.suspended_at).where(User.id == owner_id)
    )
    return suspended_at is not None


async def suspend_boxes(
    session: AsyncSession, owner_id: str, now: datetime
) -> list[str]:
    """Stop each of the owner's live boxes (one per workspace they use) at
    once as their account is suspended: wanted stopped, `stop_reason`
    `suspended` (which no other stop but an administrator's replaces, and
    nothing starts), and a new revision, so the box scaler scales it to 0 on
    its next pass. Only boxes: a v1 machine's controller is already refused
    and disconnected by the suspension. Returns the boxes' ids. The caller
    holds no other machine lock and commits."""
    store = CloudMachineStore()
    stopped: list[str] = []
    for live in await store.live_of_owner(session, owner_id):
        if live.backend != "box":
            continue
        machine = await store.locked(session, live.id)
        if machine is None or machine.state == "deleted":
            continue
        if machine.stop_reason != "suspended":  # a re-run changes nothing
            store.stop(machine, "suspended", now)
        stopped.append(machine.id)
    return stopped


async def stop_box_as_suspended(
    session: AsyncSession, machine_id: str, now: datetime
) -> bool:
    """Stop one box, by its id, as `suspend_boxes` stops its owner's live
    boxes: for a box named by what it did (an egress threat hit) rather than
    by its owner. Returns whether the box is now held stopped (for a suspension, or by an administrator's stop, which
    a suspension doesn't replace); False for a machine that isn't a live box.
    The caller holds no other machine lock and commits."""
    store = CloudMachineStore()
    machine = await store.locked(session, machine_id)
    if machine is None or machine.state == "deleted" or machine.backend != "box":
        return False
    if machine.stop_reason != "suspended":
        store.stop(machine, "suspended", now)
    return machine.stop_reason == "suspended" or admin_stopped(machine)


async def lift_box_suspension(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    owner_id: str,
    now: datetime,
) -> None:
    """When the owner's suspension is lifted, each box stopped for it stays
    stopped, held by whatever still holds it (`held_after_suspension`), or
    otherwise asleep (`idle`), so the next message wakes it through every gate
    again. The caller holds no other machine lock and commits."""
    store = CloudMachineStore()
    for live in await store.live_of_owner(session, owner_id):
        machine = await store.locked(session, live.id)
        if machine is not None and machine.stop_reason == "suspended":
            machine.stop_reason = await held_after_suspension(
                session, factory, machine.id, owner_id
            )
            machine.updated_at = now


async def held_after_suspension(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    machine_id: str,
    owner_id: str,
) -> Literal["paused", "migration", "turned_off", "idle"]:
    """The stop reason a box takes back when its owner's suspension is lifted:
    a suspension replaced a pause, a move's hold or a turn-off, and lifting it
    must not leave the box wakeable while one of those still applies. A pause
    first (it replaces both others), then a move holding the box, then a
    turn-off in every workspace the box serves (as a turn-off stops a box only
    when no other workspace needs it); otherwise `idle`."""
    if await owner_paused(session, owner_id):
        return "paused"
    if await move_holds(session, owner_id):
        return "migration"
    # The workspaces the box serves: its own, for a box, whatever rows are
    # left on it from before a box per workspace.
    tenants = [row.tenant_id for row in await workspaces_on(factory, machine_id)]
    if not tenants:
        return "idle"
    for tenant_id in tenants:
        async with tenant_session(factory, tenant_id) as scoped:
            member = await scoped.get(TenantMember, (tenant_id, owner_id))
            if member is None or member.hosted_enabled is not False:
                return "idle"
    return "turned_off"


def claim_conflict(machine: CloudMachine, now: datetime) -> str | None:
    """The reason a live machine cannot be claimed, or None when it can."""
    if machine.stop_reason == "suspended":
        return MACHINE_SUSPENDED
    if machine.stop_reason == "paused":
        return MACHINE_PAUSED
    if machine.stop_reason == "turned_off":
        return MACHINE_TURNED_OFF
    if admin_stopped(machine):
        return MACHINE_STOPPED_BY_ADMIN
    if machine.stop_reason == "migration":
        return MACHINE_MIGRATING
    if machine.state == "error" and machine.error_code == "machine_needs_attention":
        return MACHINE_NEEDS_ADMIN
    if (
        machine.desired_state == "deleted"
        or machine.state == "deleting"
        or (machine.state == "error" and retention_expired(machine, now))
    ):
        return MACHINE_BEING_REMOVED
    if machine.state == "error":
        return MACHINE_NEEDS_ATTENTION
    return None


def bump_revision(machine: CloudMachine, now: datetime) -> None:
    machine.revision += 1
    machine.running_observed_at = None
    machine.updated_at = now


def await_reconnect(machine: CloudMachine) -> None:
    """Make a still-ready machine prove itself again at its new revision.

    A running observation leaves a ready machine ready, so without this a
    restart Core never saw the stop of would never re-check the heartbeat.
    """
    if machine.state == "ready":
        machine.state = "provisioning"


# Revokes one old controller of a revived machine, in the session given (bound
# to the controller's workspace); the caller commits. Agent management's, passed
# in by the gateway, since Core's store must not import it.
RevokeController = Callable[[AsyncSession, str, str], Awaitable[None]]


async def revoke_box_controllers(
    factory: async_sessionmaker[AsyncSession],
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
    revoke: RevokeController,
) -> list[str]:
    """A box being deleted keeps its disk, and the disk holds
    its controller credential, so each of its workspace controllers is
    revoked, in its own workspace: Core forgets the credential and its own
    copy of the sealed logins, and a copy on the disk is refused. Already
    revoked is fine. A v1 machine's disk goes with it, so it's left as before.
    Returns the controller ids it revoked. Each workspace commits its own."""
    if machine.backend != "box":
        return []
    revoked: list[str] = []
    for workspace in workspaces:
        if workspace.controller_id is None:
            continue
        async with tenant_session(factory, workspace.tenant_id) as scoped:
            await revoke(scoped, workspace.tenant_id, workspace.controller_id)
            await scoped.commit()
        revoked.append(workspace.controller_id)
    return revoked


async def box_deleted(
    session: AsyncSession, machine: CloudMachine, now: datetime
) -> None:
    """A box machine wanted deleted whose box is at 0 counts as deleted: the
    box scaler never deletes a box, so this is the box's equivalent of a v1
    machine's terminate. Its disk is still in the cluster, so a durable
    `hosted.box_to_remove` entry names it for the removal step: the machine
    id and the owner's keyed id only. The caller holds the machine's lock and
    commits."""
    machine.state = "deleted"
    machine.error = None
    # A failed warm pool bind's mark stays, so the row is never revived.
    if machine.error_code != BIND_FAILED:
        machine.error_code = None
    machine.updated_at = now
    await _box_removal_entry(
        session, machine, ServerAuditAction.HOSTED_BOX_TO_REMOVE, namespace=None
    )


async def _box_removal_entry(
    session: AsyncSession,
    machine: CloudMachine,
    action: ServerAuditAction,
    *,
    namespace: str | None,
) -> None:
    """A `hosted.box_to_remove` entry or its cancel, both with the same
    target and details: the machine id and the owner's keyed id, and the
    box's namespace when the caller names it (a rollback does: the row is no
    longer a box, so the namespace is fixed here)."""
    from switch_core.visibility.dependencies import process_keyed_id_key
    from switch_core.visibility.keyed_id import KeyedIdKind

    key = process_keyed_id_key()
    details: dict[str, str] = {"machine_id": machine.id}
    if key is not None:
        details["user"] = key.keyed_id(KeyedIdKind.USER, machine.owner_id)
    if namespace is not None:
        details["namespace"] = namespace
    await record_server_audit_event(
        session,
        actor_user_id=None,
        action=action,
        target_type="box",
        target_id=_keyed_box(machine),
        details=details,
    )


class CloudMachineStore:
    async def get(self, session: AsyncSession, machine_id: str) -> CloudMachine | None:
        return await session.get(CloudMachine, machine_id, populate_existing=True)

    async def locked(
        self, session: AsyncSession, machine_id: str
    ) -> CloudMachine | None:
        await lock_machine(session, machine_id)
        return await self.get(session, machine_id)

    async def owned(
        self, session: AsyncSession, machine_id: str, owner_id: str
    ) -> CloudMachine | None:
        return cast(
            CloudMachine | None,
            await session.scalar(
                select(CloudMachine).where(
                    CloudMachine.id == machine_id,
                    CloudMachine.owner_id == owner_id,
                )
            ),
        )

    async def live_for(
        self, session: AsyncSession, owner_id: str, tenant_id: str
    ) -> CloudMachine | None:
        """The owner's live machine for this workspace: their box in it, or
        their v1 machine, which serves every workspace it's in. A person has
        at most one of each (`uq_cloud_machine_owner_box`,
        `uq_cloud_machine_owner_vm`); a v1 machine and a box in the same
        workspace never both exist, and a v1 machine wins if they ever do."""
        rows = list(
            await session.scalars(
                select(CloudMachine).where(
                    CloudMachine.owner_id == owner_id,
                    CloudMachine.state != "deleted",
                    (CloudMachine.backend == "vm")
                    | (CloudMachine.tenant_id == tenant_id),
                )
            )
        )
        return next(
            (m for m in rows if m.backend == "vm"),
            rows[0] if rows else None,
        )

    async def live_of_owner(
        self, session: AsyncSession, owner_id: str
    ) -> list[CloudMachine]:
        """Every live machine the owner has: their v1 machine, or a box in
        each workspace they use, oldest first."""
        return list(
            await session.scalars(
                select(CloudMachine)
                .where(
                    CloudMachine.owner_id == owner_id,
                    CloudMachine.state != "deleted",
                )
                .order_by(CloudMachine.created_at, CloudMachine.id)
            )
        )

    async def live_for_owner(
        self, session: AsyncSession, owner_id: str
    ) -> CloudMachine | None:
        """The owner's oldest live machine. Kept while callers move to
        `live_for` (one workspace) or `live_of_owner` (all of them): with a
        box per workspace it no longer names the one machine a person has."""
        machines = await self.live_of_owner(session, owner_id)
        return machines[0] if machines else None

    async def claim(
        self,
        session: AsyncSession,
        factory: async_sessionmaker[AsyncSession],
        *,
        owner_id: str,
        capacity: int,
        now: datetime,
        revoke: RevokeController,
        per_workspace: int,
        per_person: int,
        pool_pick: PoolPick | None,
    ) -> Claimed:
        """The owner's machine, reused or newly claimed within `capacity`,
        serving the bound workspace, and what the claim changed.

        An owner whose machine was cleaned up gets that same row back, with the
        same id, rather than a new one: a user keeps one machine id for life
        (`_revive`), its old controllers revoked through `revoke`. A new or
        revived row is always a box: no v1 machine is ever made. A live v1
        machine keeps serving its owner, joined and started as before.

        A box serves one workspace: every agent on it runs as one OS user, so
        another workspace gets a box of its own rather than joining it. A box
        already serving several (made before this rule) is reached only from
        its own, logged as a warning, and nothing of it is removed. A v1
        machine serves up to `MAX_MACHINE_WORKSPACES`.

        A machine joining a workspace takes a new revision, so it is prepared
        again with a controller for it. The caller holds `lock_claims`, so no
        other claim can count towards capacity or join the machine meanwhile.

        `per_workspace` (`hosted_launch_capacity_per_workspace`; 0 for none) caps the live machines serving the bound workspace: a new
        machine, or one joining this workspace, is refused at it.

        `per_person` (`hosted_boxes_per_person`; 0 for none) caps the owner's
        live boxes across every workspace: a new or revived box is refused at
        it, at once (`PersonBoxesFull`).

        `pool_pick` (the warm pool's T1) runs only where a brand-new `box`
        row would be inserted, after every check above: an owner with a live
        or revivable row never takes a pool box. When it claims one, the new
        row takes the pool box's id, in this same transaction, so the claim,
        its audit entry and its bind request commit with the row or not at all.
        """
        # A person whose machine is being moved to a box claims nothing: a
        # workspace joining mid-move would be one the move didn't plan for.
        if await owner_moving(session, owner_id):
            raise CloudMachineConflict(MACHINE_MIGRATING)
        await refuse_if_deleting(session, owner_id)
        # The bound workspace, from the request's own tenant context: never
        # anything the caller sent.
        tenant_id = require_tenant_id()
        machine = await self.live_for(session, owner_id, tenant_id)
        if machine is not None:
            machine = await self.locked(session, machine.id)
        # Pause, suspension and turn-off are powers over boxes: a blocked
        # person gets no box, while their v1 machine serves them as before.
        if machine is None or machine.state == "deleted" or machine.backend == "box":
            if await owner_paused(session, owner_id):
                raise CloudMachineConflict(MACHINE_PAUSED)
            if await owner_suspended(session, owner_id):
                raise CloudMachineConflict(MACHINE_SUSPENDED)
            if await owner_turned_off(session, tenant_id, owner_id):
                raise CloudMachineConflict(MACHINE_TURNED_OFF)
        if machine is not None and machine.state != "deleted":
            if (conflict := claim_conflict(machine, now)) is not None:
                raise CloudMachineConflict(conflict)
            workspace = await workspace_on(session, machine.id)
            joined = workspace is None
            change: ClaimChange | None = "joined_workspace" if joined else None
            if machine.backend == "box":
                # This workspace's own box (`live_for` found it by its
                # `tenant_id`): no other workspace ever joins it, each gets a
                # box of its own. Its row here is back if the owner left and
                # came back: the box, and its disk, were always this
                # workspace's. One from before the rule that still serves
                # others is said each time it's claimed, so the logs show
                # whether any is left.
                serving = await tenants_of_cloud_machine(factory, machine.id)
                if set(serving) - {tenant_id}:
                    logger.warning(
                        "Cloud machine %s: a box serving %d workspaces, from before a box served one.",
                        machine.id,
                        len(serving),
                    )
            elif joined:
                # A v1 machine still joins each workspace its owner opens, up to its limit.
                serving = await tenants_of_cloud_machine(factory, machine.id)
                if len(serving) >= MAX_MACHINE_WORKSPACES:
                    raise CloudMachineConflict(MACHINE_WORKSPACES_FULL)
            if joined:
                workspace = self._add_workspace(session, machine, now)
            if machine.desired_state == "retained":
                machine.desired_state = "running"
                machine.retain_until = None
                machine.stop_reason = None
                machine.active_at = now
                machine.claimed_at = now
                bump_revision(machine, now)
                await_reconnect(machine)
                change = change or "unretained"
            elif machine.desired_state == "stopped":
                self.start(machine, now)
                change = change or "restarted"
            else:
                machine.active_at = now
                if joined:
                    bump_revision(machine, now)
                    await_reconnect(machine)
            assert workspace is not None
            await session.flush()
            return Claimed(machine=machine, workspace=workspace, change=change)

        # A box made or revived from here on is one more of the owner's.
        await _refuse_if_person_full(session, owner_id, per_person)
        # The warm pool's waiting and requested boxes count towards the
        # capacity too: they're machines made, or being made, for people.
        full = await capacity_used(session) >= capacity
        picked: str | None = None
        if full:
            # Taking a waiting pool box adds nothing (it's counted already),
            # so a full server can still give one to someone who would get a
            # new row; never to an owner whose row would be revived.
            if pool_pick is None or await self._revivable(session, owner_id):
                raise CloudMachineConflict(MACHINES_FULL)
            await _refuse_if_workspace_full(session, per_workspace)
            picked = await pool_pick(session, owner_id, now)
            if picked is None:
                raise CloudMachineConflict(MACHINES_FULL)
        else:
            await _refuse_if_workspace_full(session, per_workspace)
            revived = await self._revive(session, factory, owner_id, revoke, now)
            if revived is not None:
                # A new box for an owner with no live machine, as a new
                # row is.
                machine, workspace = revived
                return Claimed(
                    machine=machine, workspace=workspace, change="new", revived=True
                )
        if picked is None and pool_pick is not None:
            picked = await pool_pick(session, owner_id, now)
        machine_id = picked or str(uuid4())
        await lock_machine(session, machine_id)
        machine = CloudMachine(
            id=machine_id,
            owner_id=owner_id,
            state="queued",
            desired_state="running",
            backend="box",
            tenant_id=tenant_id,
            active_at=now,
            claimed_at=now,
            created_at=now,
            updated_at=now,
            heartbeat={FROM_POOL_KEY: picked is not None},
        )
        _only_boxes(machine)
        session.add(machine)
        await session.flush()
        workspace = await self._workspace_for_new_box(session, machine, revoke, now)
        await session.flush()
        return Claimed(
            machine=machine,
            workspace=workspace,
            change="new",
            from_pool=picked is not None,
        )

    async def _workspace_for_new_box(
        self,
        session: AsyncSession,
        machine: CloudMachine,
        revoke: RevokeController,
        now: datetime,
    ) -> MachineWorkspace:
        """The bound workspace's row on a new box. Where the owner's row for
        this workspace is still on another box (one from before a box served
        one workspace, whose `tenant_id` is another's), that row moves onto
        the new box rather than a second being made: its controller is
        revoked now, so nothing of this workspace runs on the other box any
        longer, and the new box's controller, enrolling in its place, moves
        the owner's agents in this workspace across (`enroll`). The other
        box's files for this workspace stay on its disk, out of reach."""
        tenant_id = require_tenant_id()
        found = await session.scalar(
            select(MachineWorkspace)
            .join(CloudMachine, CloudMachine.id == MachineWorkspace.machine_id)
            .where(
                MachineWorkspace.tenant_id == tenant_id,
                MachineWorkspace.owner_id == machine.owner_id,
                MachineWorkspace.machine_id != machine.id,
                CloudMachine.backend == "box",
                CloudMachine.tenant_id.is_distinct_from(tenant_id),
            )
            .with_for_update(of=MachineWorkspace)
        )
        if found is None:
            return self._add_workspace(session, machine, now)
        logger.info(
            "Cloud machine %s: takes this workspace's row from box %s, which served it from before a box served one.",
            machine.id,
            found.machine_id,
        )
        if found.controller_id is not None:
            await revoke(session, tenant_id, found.controller_id)
        found.machine_id = machine.id
        found.enrollment_code_encrypted = None
        found.enrollment_code_revision = None
        return found

    async def _revivable(self, session: AsyncSession, owner_id: str) -> bool:
        """Whether the owner has a cleaned-up row in the bound workspace that
        `_revive` would bring back."""
        found = await session.scalar(
            select(CloudMachine.id)
            .where(
                CloudMachine.owner_id == owner_id,
                CloudMachine.state == "deleted",
                CloudMachine.error_code.is_distinct_from(BIND_FAILED),
                *_not_removed(),
                *_revivable_here(require_tenant_id()),
            )
            .limit(1)
        )
        return found is not None

    async def _revive(
        self,
        session: AsyncSession,
        factory: async_sessionmaker[AsyncSession],
        owner_id: str,
        revoke: RevokeController,
        now: datetime,
    ) -> tuple[CloudMachine, MachineWorkspace] | None:
        """Bring back the owner's cleaned-up machine row, same id, to have a
        new box made for it. None when the owner has none.

        The rules: only the row's own owner revives it (the row is
        found by owner); nothing of the old box comes back (each old controller
        is revoked, so its credential, open operations and sealed logins are
        gone, and the stored code is forgotten); workspace rows stay only where
        the owner is still a member; and a `hosted.box_revived` entry records
        it. A paused owner never gets here (`claim` refuses first). Its old
        controller ids stay on the rows, revoked, so the new controller's
        enrolment moves the owner's agents across. Membership is read once
        (`_served_still`) and the same list decides both whether to revive and
        which rows `_forget_controllers` keeps. The caller holds `lock_claims`
        and commits.
        """
        candidate = await session.scalar(
            select(CloudMachine)
            .where(
                CloudMachine.owner_id == owner_id,
                CloudMachine.state == "deleted",
                # A warm pool claim whose bind failed is never brought back:
                # its box is reaped or removed, and the person starts afresh.
                CloudMachine.error_code.is_distinct_from(BIND_FAILED),
                # Nor is a box whose removal was claimed: its namespace may
                # already be listed for the remover, or gone.
                *_not_removed(),
                # Only this workspace's: another's disk never comes back here.
                *_revivable_here(require_tenant_id()),
            )
            .order_by(CloudMachine.updated_at.desc())
            .limit(1)
        )
        if candidate is None:
            return None
        machine = await self.locked(session, candidate.id)
        if (
            machine is None
            or machine.state != "deleted"
            or machine.owner_id != owner_id
        ):
            return None
        # Again under the machine's lock, which a removal claim also takes: a
        # claim that won the race keeps the row deleted.
        from switch_core.visibility.box_removal import removal_claimed

        if await removal_claimed(session, machine.id):
            return None
        served = await self._served_still(factory, machine.id, owner_id)
        if set(served) != {require_tenant_id()}:
            # Its disk comes back with it, so it's brought back only for the
            # one workspace it served that its owner is still in: never
            # another's, nor one alongside it (an old v1 row that served
            # several they're still in becomes a new box instead).
            # Otherwise the owner gets a new box, and this one's removal goes
            # ahead.
            return None
        if machine.backend == "box":
            # Its disk is in use again: withdraw `box_deleted`'s entry, in
            # this same transaction, so nobody removes a live box's disk.
            await _box_removal_entry(
                session,
                machine,
                ServerAuditAction.HOSTED_BOX_TO_REMOVE_CANCELLED,
                namespace=None,
            )
        await self._forget_controllers(factory, machine.id, owner_id, revoke, served)
        machine.state = "queued"
        machine.desired_state = "running"
        # Revived for the box provisioner to make a box, in this workspace.
        machine.backend = "box"
        machine.tenant_id = require_tenant_id()
        machine.stop_reason = None
        machine.retain_until = None
        machine.instance_type = None
        machine.instance_id = None
        machine.data_volume_id = None
        # Its new box is made from scratch: a revived row never takes a pool box.
        machine.heartbeat = {FROM_POOL_KEY: False}
        machine.heartbeat_at = None
        machine.first_ready_at = None
        machine.error = None
        machine.error_code = None
        machine.active_at = now
        machine.claimed_at = now
        bump_revision(machine, now)
        workspace = await workspace_on(session, machine.id)
        if workspace is None:
            workspace = self._add_workspace(session, machine, now)
        await record_server_audit_event(
            session,
            actor_user_id=None,
            action=ServerAuditAction.HOSTED_BOX_REVIVED,
            target_type="box",
            target_id=_keyed_box(machine),
            details={"by": "core", "machine_id": machine.id},
        )
        _only_boxes(machine)
        await session.flush()
        return machine, workspace

    async def _served_still(
        self,
        factory: async_sessionmaker[AsyncSession],
        machine_id: str,
        owner_id: str,
    ) -> list[str]:
        """The workspaces the machine served that its owner is still a
        member of: the ones whose rows a revival keeps. The bound workspace,
        which the owner is claiming in, always counts."""
        still = []
        for tenant_id in await tenants_of_cloud_machine(factory, machine_id):
            if tenant_id == require_tenant_id():
                still.append(tenant_id)
                continue
            async with tenant_session(factory, tenant_id) as scoped:
                if await scoped.get(TenantMember, (tenant_id, owner_id)) is not None:
                    still.append(tenant_id)
        return still

    async def _forget_controllers(
        self,
        factory: async_sessionmaker[AsyncSession],
        machine_id: str,
        owner_id: str,
        revoke: RevokeController,
        members: list[str],
    ) -> None:
        """Nothing of the machine's old controllers comes back: each is
        revoked (its credential, open operations and sealed logins go), each
        stored code is forgotten, and a workspace row stays only in `members`
        (the caller's one membership read, so what it decided on is what
        survives). Every row is revoked, another workspace's left on a box
        included. The revoked ids stay on the rows, so the next
        controller to enrol moves the owner's agents across. Each workspace
        commits in its own scoped session. Shared by `_revive` and the
        migration's `flip_to_box` and `flip_back` (the same
        conditions)."""
        for tenant_id in await tenants_of_cloud_machine(factory, machine_id):
            async with tenant_session(factory, tenant_id) as scoped:
                row = await _workspace_row(scoped, machine_id)
                if row is None:
                    continue
                if row.controller_id is not None:
                    await revoke(scoped, tenant_id, row.controller_id)
                row.enrollment_code_encrypted = None
                row.enrollment_code_revision = None
                if tenant_id not in members:
                    # No link to a workspace the owner has left.
                    await scoped.execute(
                        update(AgentControllerEnrollmentCode)
                        .where(
                            AgentControllerEnrollmentCode.tenant_id == tenant_id,
                            AgentControllerEnrollmentCode.machine_workspace_id
                            == row.id,
                        )
                        .values(machine_workspace_id=None)
                    )
                    await scoped.execute(
                        delete(MachineWorkspace).where(
                            MachineWorkspace.tenant_id == tenant_id,
                            MachineWorkspace.id == row.id,
                        )
                    )
                await scoped.commit()

    async def flip_to_box(
        self,
        session: AsyncSession,
        factory: async_sessionmaker[AsyncSession],
        machine: CloudMachine,
        owner_id: str,
        revoke: RevokeController,
        now: datetime,
        *,
        box_generation: int,
    ) -> None:
        """The migration's step 4: the person's frozen v1 machine row becomes
        a box, same id, for the box provisioner to make. `box_generation` is
        the move's attempt: 0 for the first, N after the Nth retry, so a
        retried move's box has a name of its own (`visibility/box_identity`). The revive variant that
        starts from a stopped `vm` row rather than a `deleted` one.

        Refused unless the row is the person's own, a `vm`, frozen for the
        move (desired and observed `stopped`, `stop_reason` `migration`). The
        v1 controller stops listing a `box`, and leaves its stopped VM and
        disk as they are (the controller's own tests). Refused too
        (`ServesSeveralWorkspaces`), changing nothing, while the machine serves
        more than one workspace the owner is a member of: a box serves one, and
        the machine lock keeps a claim from joining meanwhile. The caller holds
        the machine lock and the migration's, has recorded the v1 values a
        rollback needs, and commits.
        """
        if (
            machine.owner_id != owner_id
            or machine.backend != "vm"
            or machine.desired_state != "stopped"
            or machine.state != "stopped"
            or machine.stop_reason != "migration"
        ):
            raise CloudMachineConflict("The machine isn't frozen for the move.")
        # The move refuses a v1 machine serving more than one workspace
        # (`hosted_migration`), so the box is that one workspace's own. Only
        # workspaces the person is still in, read once: `_forget_controllers`
        # keeps exactly these rows and drops the rest, which never move.
        members = await member_workspaces(factory, machine.id, owner_id)
        if len(members) > 1:
            raise ServesSeveralWorkspaces(
                f"The machine serves {len(members)} workspaces; a box serves one."
            )
        if not members:
            raise CloudMachineConflict(
                "The machine must serve exactly one workspace to move."
            )
        await self._forget_controllers(factory, machine.id, owner_id, revoke, members)
        # Only rows outside `members` were dropped, and the machine lock keeps
        # a claim from adding one, so this holds unless that lock was bypassed.
        surviving = await tenants_of_cloud_machine(factory, machine.id)
        if len(surviving) > 1:
            raise ServesSeveralWorkspaces(
                f"The machine serves {len(surviving)} workspaces; a box serves one."
            )
        await self._set_moving_from(factory, machine.id, hold=True)
        machine.backend = "box"
        machine.tenant_id = members[0]
        machine.box_generation = box_generation
        machine.state = "queued"
        machine.desired_state = "running"
        machine.stop_reason = None
        machine.retain_until = None
        machine.instance_type = None
        machine.instance_id = None
        machine.data_volume_id = None
        machine.heartbeat = None
        machine.heartbeat_at = None
        machine.running_observed_at = None
        # A new box: its first ready counts as new, with its provisioning time.
        machine.first_ready_at = None
        machine.error = None
        machine.error_code = None
        machine.active_at = now
        bump_revision(machine, now)
        # The same entry a revival writes, so the box provisioner asks for a box
        # for a machine whose v1 controllers once enrolled (`box_provision`).
        await record_server_audit_event(
            session,
            actor_user_id=None,
            action=ServerAuditAction.HOSTED_BOX_REVIVED,
            target_type="box",
            target_id=_keyed_box(machine),
            details={"by": "migration", "machine_id": machine.id},
        )
        await session.flush()

    async def flip_back(
        self,
        session: AsyncSession,
        factory: async_sessionmaker[AsyncSession],
        machine: CloudMachine,
        owner_id: str,
        revoke: RevokeController,
        *,
        instance_id: str | None,
        data_volume_id: str,
        instance_type: str | None,
        box_namespace: str,
        now: datetime,
    ) -> None:
        """The migration's rollback: the person's box, once stopped for it,
        becomes their `vm` again, with the v1 machine's disk, and starts. The
        box's controllers are revoked as `flip_to_box` revoked the v1 ones,
        and no old v1 controller comes back: the v1 machine enrols afresh with
        a new code and the agents move back. With that code in its boot data,
        the v1 controller starts a new VM on the same disk (the controller's
        own tests). The box itself, and the copy on its disk, are named for
        removal (`box_removal.rolled_back_box`). The caller holds the locks and
        commits.
        """
        if (
            machine.owner_id != owner_id
            or machine.backend != "box"
            or machine.desired_state != "stopped"
            or machine.state != "stopped"
            or machine.stop_reason != "migration"
        ):
            raise CloudMachineConflict("The box isn't stopped for the rollback.")
        await self._forget_controllers(
            factory,
            machine.id,
            owner_id,
            revoke,
            await member_workspaces(factory, machine.id, owner_id),
        )
        await self._set_moving_from(factory, machine.id, hold=False)
        # The box holds the person's copied files and is no longer theirs to
        # run: named for removal under its namespace, fixed now, since the row
        # stops being a box.
        await _box_removal_entry(
            session,
            machine,
            ServerAuditAction.HOSTED_BOX_TO_REMOVE,
            namespace=box_namespace,
        )
        machine.backend = "vm"
        machine.state = "queued"
        machine.desired_state = "running"
        machine.stop_reason = None
        machine.retain_until = None
        machine.instance_id = instance_id
        machine.data_volume_id = data_volume_id
        machine.instance_type = instance_type
        machine.heartbeat = None
        machine.heartbeat_at = None
        machine.running_observed_at = None
        machine.error = None
        machine.error_code = None
        machine.active_at = now
        bump_revision(machine, now)
        await session.flush()

    async def release_hold(
        self,
        session: AsyncSession,
        factory: async_sessionmaker[AsyncSession],
        machine: CloudMachine,
        owner_id: str,
        revoke: RevokeController,
        now: datetime,
    ) -> None:
        """The migration's release, once the copy is verified: the box's
        first-start controllers are revoked and their codes forgotten, each
        workspace's v1 controller goes back as its `controller_id`, and the box
        starts. It enrols with a fresh code, and the enrolment moves the
        owner's agents from that v1 controller, ids kept. Refused unless the
        box is the person's, held stopped for the move. The caller holds the
        locks and commits."""
        if (
            machine.owner_id != owner_id
            or machine.backend != "box"
            or machine.desired_state != "stopped"
            or machine.state != "stopped"
            or machine.stop_reason != "migration"
        ):
            raise CloudMachineConflict("The box isn't held for the move.")
        await self._forget_controllers(
            factory,
            machine.id,
            owner_id,
            revoke,
            await member_workspaces(factory, machine.id, owner_id),
        )
        await self._set_moving_from(factory, machine.id, hold=False)
        machine.stop_reason = None
        self.start(machine, now)
        await session.flush()

    async def lift_move_hold(
        self, factory: async_sessionmaker[AsyncSession], machine_id: str
    ) -> None:
        """A rollback before the flip: lift any hold on the agents that a
        flip left behind when it died after its per-workspace commits and
        before its own, so the v1 machine's next controller takes them.
        Nothing to do when no flip ran. Each workspace commits its own."""
        await self._set_moving_from(factory, machine_id, hold=False)

    async def _set_moving_from(
        self,
        factory: async_sessionmaker[AsyncSession],
        machine_id: str,
        *,
        hold: bool,
    ) -> None:
        """`hold`: keep each workspace's current (v1) controller as the one the
        agents stay on, so no enrolment moves them meanwhile. Otherwise put it
        back as `controller_id`, so the next enrolment moves them from it."""
        for tenant_id in await tenants_of_cloud_machine(factory, machine_id):
            async with tenant_session(factory, tenant_id) as scoped:
                row = await workspace_on(scoped, machine_id)
                if row is None:
                    continue
                if hold:
                    if row.moving_from_controller_id is None:
                        row.moving_from_controller_id = row.controller_id
                elif row.moving_from_controller_id is not None:
                    row.controller_id = row.moving_from_controller_id
                    row.moving_from_controller_id = None
                await scoped.commit()

    def _add_workspace(
        self, session: AsyncSession, machine: CloudMachine, now: datetime
    ) -> MachineWorkspace:
        workspace = MachineWorkspace(
            id=str(uuid4()),
            machine_id=machine.id,
            owner_id=machine.owner_id,
            created_at=now,
        )
        session.add(workspace)
        return workspace

    def start(self, machine: CloudMachine, now: datetime) -> None:
        # An operator's pause holds: nothing starts the box until a resume
        # clears it, whichever path asks. So does a suspension, until it's
        # lifted, and a turn-off, until the admin turns the person back on.
        if machine.stop_reason == "suspended":
            raise CloudMachineConflict(MACHINE_SUSPENDED)
        if machine.stop_reason == "paused":
            raise CloudMachineConflict(MACHINE_PAUSED)
        if machine.stop_reason == "turned_off":
            raise CloudMachineConflict(MACHINE_TURNED_OFF)
        if admin_stopped(machine):
            raise CloudMachineConflict(MACHINE_STOPPED_BY_ADMIN)
        # Nor does anything start a machine frozen for the move to a box: only
        # the migration itself clears that.
        if machine.stop_reason == "migration":
            raise CloudMachineConflict(MACHINE_MIGRATING)
        if machine.desired_state != "running":
            machine.desired_state = "running"
            machine.stop_reason = None
            bump_revision(machine, now)
            await_reconnect(machine)
        machine.active_at = now

    def stop(
        self,
        machine: CloudMachine,
        reason: Literal[
            "idle", "owner", "paused", "turned_off", "admin", "migration", "suspended"
        ],
        now: datetime,
    ) -> None:
        # Only an administrator's release lifts their stop, only an operator's
        # resume clears a pause, only turning the person on clears a
        # turn-off, and only lifting a suspension clears that: no other stop
        # replaces any of them. An administrator's stop replaces each, and a
        # suspension replaces a pause or a turn-off.
        if admin_stopped(machine) and reason != "admin":
            return
        if machine.stop_reason == "suspended" and reason not in ("suspended", "admin"):
            return
        if machine.stop_reason == "paused" and reason not in (
            "paused",
            "admin",
            "suspended",
        ):
            return
        # A migration's freeze holds the same way: only a pause, a suspension
        # or an administrator's stop replaces it (and the move then refuses to
        # carry on).
        if machine.stop_reason == "migration" and reason not in (
            "paused",
            "admin",
            "migration",
            "suspended",
        ):
            return
        if machine.stop_reason == "turned_off" and reason not in (
            "paused",
            "turned_off",
            "admin",
            "suspended",
        ):
            return
        machine.desired_state = "stopped"
        machine.stop_reason = reason
        bump_revision(machine, now)

    def admin_stop(self, machine: CloudMachine, now: datetime) -> None:
        """Hold the machine stopped until an administrator releases it. A
        retained machine stays retained, its disk kept, and cannot be claimed.
        The caller holds the machine lock and commits."""
        if admin_stopped(machine):
            raise CloudMachineConflict(
                "The cloud machine is already stopped by an administrator."
            )
        if machine.desired_state == "deleted" or machine.state in {
            "deleting",
            "deleted",
        }:
            raise CloudMachineConflict(
                f"The cloud machine is being deleted ({machine.state}); it cannot be stopped."
            )
        if machine.desired_state == "retained":
            machine.stop_reason = "admin"
            machine.updated_at = now
            return
        self.stop(machine, "admin", now)

    def admin_release(
        self, machine: CloudMachine, now: datetime, *, move_holds: bool
    ) -> None:
        """Lift an administrator's stop: a stopped machine stays stopped, as
        if its owner had stopped it, until its owner starts it again. When
        `move_holds` (`move_holds()`: a move to a box holds this machine at its
        current step), the move's hold comes back instead, so nothing but the
        move starts it and the move can carry on. A machine in error is
        retried, since its error is usually the isolation the administrator has
        just undone; if the cause remains, the hosted controller reports the
        error again. The caller holds the machine lock and commits."""
        if not admin_stopped(machine):
            raise CloudMachineConflict(
                "The cloud machine was not stopped by an administrator."
            )
        if move_holds:
            machine.stop_reason = "migration"
        else:
            machine.stop_reason = (
                "owner" if machine.desired_state == "stopped" else None
            )
        machine.updated_at = now
        if machine.state == "error":
            self.retry(machine, now)

    def retry(self, machine: CloudMachine, now: datetime) -> None:
        # A box Core marked as not made, or whose start Core gave up on and
        # stopped, was stopped by Core, not by anyone (no stop reason): Retry
        # wants it running again. A stop someone made
        # (owner, idle, admin, pause, turn-off) is left as it is.
        stopped_by_core = ("box_not_made",) + (
            # The late-start stop (boxes only).
            ("machine_needs_attention", "machine_connect_timeout", "no_room")
            if machine.backend == "box"
            else ()
        )
        if (
            machine.error_code in stopped_by_core
            and machine.desired_state == "stopped"
            and machine.stop_reason is None
        ):
            machine.desired_state = "running"
        machine.state = "queued"
        machine.error = None
        machine.error_code = None
        bump_revision(machine, now)

    async def retain_if_empty(
        self,
        machine: CloudMachine,
        workspaces: list[WorkspaceOnMachine],
        *,
        retention_days: int,
        now: datetime,
    ) -> bool:
        """Retain the machine's disk once no workspace has a managed agent on it.

        Returns whether it did. The caller holds the machine lock, read
        `workspaces` under it (`workspaces_on`), and commits.
        """
        if not retains(machine, workspaces):
            return False
        machine.desired_state = "retained"
        machine.stop_reason = None
        machine.retain_until = now + timedelta(days=retention_days)
        bump_revision(machine, now)
        return True

    async def release_if_empty(
        self,
        machine: CloudMachine,
        workspaces: list[WorkspaceOnMachine],
        *,
        retention_days: int,
        now: datetime,
    ) -> bool:
        """Retain an agentless machine, expiring at once if no controller of
        it ever enrolled: then its disk holds nothing worth keeping. The caller
        holds the machine lock and commits.
        """
        if not await self.retain_if_empty(
            machine, workspaces, retention_days=retention_days, now=now
        ):
            return False
        if not ever_hosted(workspaces):
            machine.retain_until = now
        return True


def retains(machine: CloudMachine, workspaces: list[WorkspaceOnMachine]) -> bool:
    """Whether `retain_if_empty` would retain the machine: no workspace has a
    managed agent on it, and nothing holds it as it was left."""
    if any(workspace.agent_count for workspace in workspaces):
        return False
    # A paused, turned-off or administrator-stopped machine stays as it was
    # left: clean-up never retains it, so its disk never expires.
    # Nor does a v1 machine frozen for the move: retaining would end its VM,
    # which a rollback needs.
    return machine.stop_reason not in (
        "paused",
        "turned_off",
        "admin",
        "migration",
        "suspended",
    )


def onboarding(
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
    grace: timedelta,
    now: datetime,
) -> bool:
    """Whether the box's person is still setting up: it has no managed agent
    yet and was claimed, new or brought back, less than `grace` ago. Core then
    never retains or removes it, and an idle one sleeps instead; past `grace`
    the usual rules apply, so an onboarding never finished can't keep a box."""
    return (
        grace > timedelta(0)
        and machine.backend == "box"
        and machine.claimed_at is not None
        and now - machine.claimed_at < grace
        and not any(workspace.agent_count for workspace in workspaces)
    )


def ever_hosted(workspaces: list[WorkspaceOnMachine]) -> bool:
    """Whether the machine's disk may hold anything worth keeping: a
    controller of it ever enrolled."""
    return any(workspace.controller_id is not None for workspace in workspaces)


def _keyed_workspace(tenant_id: str) -> str | None:
    """The workspace's keyed id, for a log line; None before a key is loaded."""
    from switch_core.visibility.dependencies import process_keyed_id_key
    from switch_core.visibility.keyed_id import KeyedIdKind

    key = process_keyed_id_key()
    return None if key is None else key.keyed_id(KeyedIdKind.WORKSPACE, tenant_id)


def _keyed_box(machine: CloudMachine) -> str | None:
    """The machine's current box's keyed id, as the box provisioning entries
    carry it; None before a key is loaded (a test that builds no app)."""
    # Imported here: visibility reads this store, so it can't be imported at
    # the top without a cycle.
    from switch_core.visibility.box_identity import box_keyed_id
    from switch_core.visibility.dependencies import process_keyed_id_key

    key = process_keyed_id_key()
    return None if key is None else box_keyed_id(key, machine)

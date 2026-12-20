"""Moving one person from their v1 machine to a v2 box.

An operator moves a person's v1 machine (an EC2 VM and its disk) to a v2 box
in place: the person's one machine row turns from `vm` into `box`, same id, and
the box provisioner makes the box. Everything a rollback needs is kept on the
person's `hosted_migrations` row. The steps, each run once and recorded:

1. **Freeze** (`freezing`): stop the v1 machine with `stop_reason` `migration`.
   Nothing else starts it again, and the idle clean-up never retains it, so
   its VM survives for a rollback. **Frozen** (`frozen`) once the v1
   controller reports it stopped.
2. **Snapshot** (`snapshot`): the id of the safety snapshot of its disk, taken
   outside Core, is recorded.
3. **Flip** (`flipped`): the row becomes a box (`flip_to_box`, the revive
   variant): the v1 controllers are revoked and their codes forgotten, and a
   workspace stays only where the person is still a member. Each workspace
   keeps its v1 controller as the one the agents stay on, so the box takes
   none of them when it enrols. the box provisioner makes the box, which starts
   once, so its disk exists.
4. **Hold** (`holding`, then `held`): Core stops the box with `stop_reason`
   `migration`, and nothing starts it (no message, no owner, no restart)
   until the copy is verified.
5. **Copy** (`copied`, or `copy_failed` to run it again): the copy job's
   counts are recorded, only while the box is held, and only for this same
   row and owner.
6. **Release** (`released`): the box's first-start controllers are revoked,
   each workspace's v1 controller goes back, and the box starts. It enrols
   with a fresh code, and the enrolment moves the agents, ids kept.
7. **Done** (`done`): every workspace's controller has enrolled and reported.

Then the person gives their AI logins again in Console (nothing moves them).
A rollback is open until the clean-up, which only records that the window has
passed: destroying the VM, disk and snapshot is outside Core.

A rollback past the flip names the box for removal, and its name is never
issued again, so `run` can't simply start over. An operator's **retry**
(`retry`, with a fixed cause code) starts the move again once that box is
confirmed gone: the attempt goes up, and the next flip gives the machine a
box of generation N, with a name of its own (`box_identity`). At most
`MAX_RETRIES`; after that a further move is the lead's decision.

Every call is a dry run unless `execute` is set: it says what would happen and
changes nothing. One run at a time per person (a lock, refused at once if
held). Operators only: the caller has checked that, and the operator is the
actor of every audit entry, which carries the person's and box's keyed ids and
counts, never names, file names or anything the person wrote. v2 only.

A box serves one workspace, so a move doesn't start, and doesn't flip, for a
v1 machine serving more than one workspace the person is still a member of
(`several_workspaces`): one that came to serve another after the start stays
where it is, the v1 machine frozen, for an operator to roll back or resolve.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.box_cluster import box_cluster_on
from switch_core.config import SwitchConfig
from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentDefinition,
    CloudMachine,
    HostedMigration,
    SealedProviderLogin,
    ServerAuditEvent,
    TenantMember,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import (
    MOVE_FINISHED,
    CloudMachineConflict,
    CloudMachineStore,
    RevokeController,
    ServesSeveralWorkspaces,
    admin_stopped,
    owner_suspended,
    workspace_on,
)
from switch_core.db.tenant_lookup import tenants_of_cloud_machine
from switch_core.tenant_context import no_tenant
from switch_core.visibility.alerts import (
    Condition,
    Verdict,
    apply_alert,
    open_alerts,
)
from switch_core.visibility.box_identity import box_keyed_id, box_keyed_id_at
from switch_core.visibility.box_provision import (
    box_namespace_for,
    boxes_made,
    current_box_namespace,
)
from switch_core.visibility.box_removal import removal_state
from switch_core.visibility.keyed_id import KeyedIdKey, KeyedIdKind

#: How long the v1 VM, disk and snapshot are kept after a move.
logger = logging.getLogger(__name__)

ROLLBACK_WINDOW = timedelta(days=7)
#: An EBS snapshot id, as EC2 writes them.
SNAPSHOT_ID = re.compile(r"^snap-[0-9a-f]{8,17}$")
#: An EBS volume id, as EC2 writes them.
VOLUME_ID = re.compile(r"^vol-[0-9a-f]{8,17}$")
#: The longest a copy may report taking.
MAX_COPY_SECONDS = 7 * 24 * 3600
#: The most a copy report may claim: far beyond any one person's disk.
MAX_FILES = 50_000_000
MAX_BYTES = 64 * 1024**4

Step = Literal[
    "freezing",
    "frozen",
    "snapshot",
    "flipped",
    "holding",
    "held",
    "copy_failed",
    "copied",
    "released",
    "done",
    "rolled_back",
    "cleaned",
]
#: Steps after which the move is over; a new one may start after a rollback.
FINISHED: frozenset[str] = MOVE_FINISHED
#: Steps a rollback undoes by unfreezing the v1 machine (the row is still `vm`).
BEFORE_FLIP: frozenset[str] = frozenset({"freezing", "frozen", "snapshot"})
#: Steps a rollback undoes by turning the box back into the v1 machine.
AFTER_FLIP: frozenset[str] = frozenset(
    {"flipped", "holding", "held", "copy_failed", "copied", "released", "done"}
)
#: Steps during which Core holds the box stopped (`stop_reason` `migration`).
HELD: frozenset[str] = frozenset({"holding", "held", "copy_failed", "copied"})
#: How many times an operator may retry a move rolled back past its flip.
MAX_RETRIES = 2
#: Why a move is retried, as the operator says it: a fixed code, never text,
#: so the audit carries nothing anyone wrote.
RETRY_CAUSES: frozenset[str] = frozenset(
    {"copy_failed", "box_failed", "enrol_failed", "other"}
)


class MigrationRefused(Exception):
    """The move can't take this step. `code` is fixed, for the caller to word."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CopyReport:
    """What the copy job reports for the box it copied into: the box, the
    workspaces it copied (tenant ids, as the manifest named them), counts, the
    volume it read from (made from the snapshot) and how long it took. No file
    names. Any checksum mismatch refuses the report."""

    machine_id: str
    workspaces: tuple[str, ...]
    files: int
    bytes: int
    symlinks_skipped: int
    refused: int
    checksum_mismatches: int
    source_volume_id: str
    seconds: int


@dataclass(frozen=True)
class WorkspacePlan:
    workspace: str | None  # keyed
    still_member: bool
    agents: list[tuple[str, str]]  # (agent id, name): they move only if still a member
    providers: list[str]  # names of the AI logins given on the v1 controller


@dataclass
class Plan:
    """What a run would do, and what stands in its way. Read only."""

    person: str | None  # keyed
    box: str | None  # keyed
    step: str | None
    refusals: list[str] = field(default_factory=list)
    workspaces: list[WorkspacePlan] = field(default_factory=list)
    disk_total_bytes: int | None = None
    disk_used_bytes: int | None = None
    #: When the v1 machine last reported; its figures may be stale (rule 3).
    reported_at: datetime | None = None
    boxes_made: int | None = None
    box_ceiling: int | None = None
    #: 0 for the first move, then 1 and 2 after each retry.
    attempt: int = 0
    #: The box's namespace: its current box's, or the one a retried move's
    #: next flip gives it. None when it's decided only as the box is made.
    namespace: str | None = None
    next: str = ""


@dataclass(frozen=True)
class Outcome:
    executed: bool
    step_before: str | None
    step_after: str | None
    note: str


@dataclass(frozen=True)
class Manifest:
    """What the copy job copies, from Core's own record: the box and its
    namespace, the snapshot to copy from, and each still-member workspace's
    agents, by id. Only while the box is held for the copy."""

    machine_id: str
    person: str | None  # keyed
    namespace: str | None  # the box's own, as Core issued it
    snapshot_id: str | None
    workspaces: list[tuple[str, list[str]]]  # (tenant id, agent ids)
    # Each workspace's row id on the machine: the key of its seat on the v1
    # disk (`.switch-controllers.json`), so the copy job finds the seat
    # without guessing. The row outlives the flip.
    seat_keys: dict[str, str] = field(default_factory=dict)
    # Each workspace's v1 controller, which the seat map on the v1 disk names
    # beside the seat key. The disk is the person's own input, so the copy
    # job takes a seat only when both match Core's record.
    v1_controller_ids: dict[str, str] = field(default_factory=dict)
    # Each agent's name and own folder, from its definition in Core: the box
    # names an agent's default folder after it, and an agent with a folder of
    # its own isn't copied by this version (the copy job refuses).
    agents: dict[str, tuple[str, str | None]] = field(default_factory=dict)


@dataclass(frozen=True)
class MigrationRecord:
    """The move's record as the cloud-side scripts need it (`snapshot`,
    `clean-up --execute`): the machine, the person's keyed id for the
    snapshot's tags, the step, and the v1 resources. None where not set yet."""

    machine_id: str | None
    owner_keyed_id: str | None
    step: str | None
    v1_instance_id: str | None
    v1_data_volume_id: str | None
    snapshot_id: str | None
    done_at: datetime | None
    #: 0 for the first move, then 1 and 2 after each retry.
    attempt: int


class HostedMigrations:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        config: SwitchConfig,
        *,
        revoke: RevokeController,
        box_allowed: Callable[[CloudMachine], Awaitable[bool]],
        key: KeyedIdKey | None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._factory = factory
        self._config = config
        self._revoke = revoke
        self._box_allowed = box_allowed
        self._key = key
        self._now = now
        self._store = CloudMachineStore()

    # ── reading ──────────────────────────────────────────────────────────

    async def plan(self, owner_id: str) -> Plan:
        """The dry run: the person's machine, workspaces, agents, providers,
        disk, the box ceiling and what a run would do next."""
        with no_tenant():
            async with self._factory() as session:
                record = await session.get(HostedMigration, owner_id)
                machine = await self._machine_of(session, owner_id, record)
                plan = Plan(
                    person=self._keyed(KeyedIdKind.USER, owner_id),
                    box=(
                        box_keyed_id(self._key, machine)
                        if machine is not None and self._key is not None
                        else None
                    ),
                    step=record.step if record else None,
                    box_ceiling=self._config.hosted_box_ceiling,
                    boxes_made=await boxes_made(session),
                )
                plan.attempt = record.attempt if record else 0
                if machine is not None:
                    plan.namespace = await self._planned_namespace(
                        session, machine, owner_id, plan.attempt
                    )
                    disk = (machine.heartbeat or {}).get("disk") or {}
                    plan.disk_total_bytes = _int_or_none(disk.get("total_bytes"))
                    available = _int_or_none(disk.get("available_bytes"))
                    if plan.disk_total_bytes is not None and available is not None:
                        plan.disk_used_bytes = plan.disk_total_bytes - available
                    plan.reported_at = machine.heartbeat_at
        if machine is not None:
            plan.workspaces = await self._workspaces(machine.id, owner_id)
        plan.refusals = await self._refusals(owner_id, record, machine, plan)
        plan.next = _next(record, plan.refusals)
        return plan

    async def record(self, owner_id: str) -> MigrationRecord:
        """The person's move as recorded. Read only: no lock, no audit."""
        with no_tenant():
            async with self._factory() as session:
                record = await session.get(HostedMigration, owner_id)
                return MigrationRecord(
                    machine_id=record.machine_id if record else None,
                    owner_keyed_id=self._keyed(KeyedIdKind.USER, owner_id),
                    step=record.step if record else None,
                    v1_instance_id=record.v1_instance_id if record else None,
                    v1_data_volume_id=record.v1_data_volume_id if record else None,
                    snapshot_id=record.snapshot_id if record else None,
                    done_at=record.done_at if record else None,
                    attempt=record.attempt if record else 0,
                )

    async def copy_manifest(self, owner_id: str) -> Manifest:
        """The agents the copy job copies, named from Core's record only."""
        with no_tenant():
            async with self._factory() as session:
                record = await session.get(HostedMigration, owner_id)
                if record is None or record.step not in ("held", "copy_failed"):
                    raise MigrationRefused(
                        "not_held", "The move isn't at the copy step."
                    )
                machine = await session.get(CloudMachine, record.machine_id)
                _require_box_of(machine, owner_id, record)
                assert machine is not None
                machine_id = record.machine_id
                snapshot_id = record.snapshot_id
                namespace = await self._box_namespace(session, machine, owner_id)
        workspaces = []
        seat_keys: dict[str, str] = {}
        v1_controller_ids: dict[str, str] = {}
        agents: dict[str, tuple[str, str | None]] = {}
        for plan_tenant, agent_ids in await self._agents_by_workspace(
            machine_id, owner_id
        ):
            workspaces.append((plan_tenant, agent_ids))
            async with tenant_session(self._factory, plan_tenant) as scoped:
                row = await workspace_on(scoped, machine_id)
                if row is None:
                    raise MigrationRefused(
                        "target_mismatch", "A workspace left the box during the move."
                    )
                if row.moving_from_controller_id is None:
                    raise MigrationRefused(
                        "target_mismatch",
                        "A workspace on the box has no v1 controller to copy from.",
                    )
                seat_keys[plan_tenant] = row.id
                v1_controller_ids[plan_tenant] = row.moving_from_controller_id
                for agent_id, name, definition in (
                    await scoped.execute(
                        select(Agent.id, Agent.name, AgentDefinition.definition)
                        .join(
                            AgentDefinition,
                            (AgentDefinition.tenant_id == Agent.tenant_id)
                            & (AgentDefinition.agent_id == Agent.id),
                        )
                        .where(
                            Agent.tenant_id == plan_tenant,
                            Agent.id.in_(agent_ids),
                        )
                    )
                ).all():
                    directory = definition.get("directory")
                    if not isinstance(name, str) or not (
                        directory is None or isinstance(directory, str)
                    ):
                        raise MigrationRefused(
                            "bad_definition", "An agent has no usable name or folder."
                        )
                    agents[agent_id] = (name, directory)
                if not set(agent_ids) <= set(agents):
                    raise MigrationRefused(
                        "bad_definition", "An agent on the box has no definition."
                    )
        return Manifest(
            machine_id=machine_id,
            person=self._keyed(KeyedIdKind.USER, owner_id),
            namespace=namespace,
            snapshot_id=snapshot_id,
            workspaces=workspaces,
            seat_keys=seat_keys,
            v1_controller_ids=v1_controller_ids,
            agents=agents,
        )

    # ── the move ─────────────────────────────────────────────────────────

    async def run(
        self,
        owner_id: str,
        *,
        operator_id: str,
        execute: bool = False,
        snapshot_id: str | None = None,
        copied: CopyReport | None = None,
        copy_failed: bool = False,
    ) -> Outcome:
        """Take the next step of the person's move, if it can be taken now.
        A dry run unless `execute`. `copy_failed` records that the copy job
        failed: the box stays held, and the copy can be run again."""
        _require_v2()
        if execute:
            self._require_key()
        plan = await self.plan(owner_id)
        if plan.refusals:
            raise MigrationRefused(plan.refusals[0], f"Refused: {plan.refusals[0]}.")
        if not execute:
            return Outcome(False, plan.step, plan.step, plan.next)
        now = self._now()
        with no_tenant():
            async with self._factory() as session:
                await self._lock(session, owner_id)
                record = await session.get(
                    HostedMigration, owner_id, with_for_update=True
                )
                if record is not None and record.step in ("done", "cleaned"):
                    # Read before the rollback, which expires the row: reading it
                    # after would be a lazy load outside the async context.
                    finished = record.step
                    await session.rollback()
                    return Outcome(True, finished, finished, "Nothing to do.")
                if record is None or record.step == "rolled_back":
                    return await self._freeze(
                        session, owner_id, record, operator_id, now
                    )
                machine = await self._store.locked(session, record.machine_id)
                if machine is None or machine.owner_id != owner_id:
                    raise MigrationRefused(
                        "no_machine", "The person's machine is gone."
                    )
                before = record.step
                if (copied is not None or copy_failed) and record.step not in (
                    "held",
                    "copy_failed",
                ):
                    # A copy report only while the box is held for it.
                    raise MigrationRefused(
                        "not_held", "The move isn't at the copy step."
                    )
                if record.step == "freezing":
                    if not _frozen(machine):
                        await session.rollback()
                        return Outcome(
                            True, before, before, "Waiting for the v1 machine to stop."
                        )
                    record.step = "frozen"
                elif record.step == "frozen":
                    if snapshot_id is None or not SNAPSHOT_ID.match(snapshot_id):
                        raise MigrationRefused(
                            "snapshot_needed", "Give the snapshot id of the v1 disk."
                        )
                    record.snapshot_id = snapshot_id
                    record.step = "snapshot"
                elif record.step == "snapshot":
                    if await boxes_made(session) >= self._config.hosted_box_ceiling:
                        raise MigrationRefused(
                            "box_ceiling", "The box ceiling is reached."
                        )
                    try:
                        await self._store.flip_to_box(
                            session,
                            self._factory,
                            machine,
                            owner_id,
                            self._revoke,
                            now,
                            box_generation=record.attempt,
                        )
                    except ServesSeveralWorkspaces as error:
                        raise MigrationRefused(
                            "several_workspaces", str(error)
                        ) from None
                    except CloudMachineConflict as error:
                        raise MigrationRefused("not_frozen", str(error)) from None
                    record.step = "flipped"
                elif record.step == "flipped":
                    # The box has started once, so its disk exists: hold it
                    # stopped for the copy.
                    if machine.state != "ready":
                        await session.rollback()
                        return Outcome(
                            True, before, before, "Waiting for the box's first start."
                        )
                    self._store.stop(machine, "migration", now)
                    record.step = "holding"
                elif record.step == "holding":
                    if not _box_stopped(machine):
                        await session.rollback()
                        return Outcome(
                            True, before, before, "Waiting for the box to stop."
                        )
                    record.step = "held"
                elif record.step in ("held", "copy_failed"):
                    if copy_failed:
                        record.step = "copy_failed"
                    else:
                        expected = {
                            tenant
                            for tenant, _agents in await self._agents_by_workspace(
                                machine.id, owner_id
                            )
                        }
                        _check_copy(copied, record, machine, owner_id, expected)
                        assert copied is not None
                        record.files_copied = copied.files
                        record.bytes_copied = copied.bytes
                        record.symlinks_skipped = copied.symlinks_skipped
                        record.copy_refused = copied.refused
                        record.copy_seconds = copied.seconds
                        record.copy_source_volume_id = copied.source_volume_id
                        record.step = "copied"
                elif record.step == "copied":
                    try:
                        await self._store.release_hold(
                            session, self._factory, machine, owner_id, self._revoke, now
                        )
                    except CloudMachineConflict as error:
                        raise MigrationRefused("not_held", str(error)) from None
                    record.step = "released"
                elif record.step == "released":
                    if not await self._enrolled(machine.id, owner_id):
                        await session.rollback()
                        return Outcome(
                            True,
                            before,
                            before,
                            "Waiting for the box's controllers to enrol.",
                        )
                    record.step = "done"
                    record.done_at = now
                record.updated_at = now
                await self._audit(
                    session,
                    operator_id,
                    owner_id,
                    machine.id,
                    ServerAuditAction.HOSTED_MIGRATION_DONE
                    if record.step == "done"
                    else ServerAuditAction.HOSTED_MIGRATION_STEP,
                    record,
                )
                after = record.step
                await session.commit()
        return Outcome(True, before, after, f"Now {after}.")

    async def rollback(
        self, owner_id: str, *, operator_id: str, execute: bool = False
    ) -> Outcome:
        """Undo the move before its clean-up: unfreeze the v1 machine, or turn
        the box back into it on its own disk. Files written on the box are not
        copied back."""
        _require_v2()
        if execute:
            self._require_key()
        now = self._now()
        with no_tenant():
            async with self._factory() as session:
                if execute:
                    await self._lock(session, owner_id)
                record = await session.get(
                    HostedMigration, owner_id, with_for_update=execute
                )
                if record is None or record.step in ("rolled_back", "cleaned"):
                    raise MigrationRefused(
                        "nothing_to_undo", "There's no move to undo."
                    )
                machine = await self._store.locked(session, record.machine_id)
                if machine is None or machine.owner_id != owner_id:
                    raise MigrationRefused(
                        "no_machine", "The person's machine is gone."
                    )
                if record.step in AFTER_FLIP and record.v1_data_volume_id is None:
                    raise MigrationRefused("no_v1_disk", "The v1 disk wasn't recorded.")
                before = record.step
                if not execute:
                    await session.rollback()
                    return Outcome(False, before, "rolled_back", _undo_note(before))
                if before in BEFORE_FLIP:
                    if machine.backend != "vm" or machine.stop_reason != "migration":
                        raise MigrationRefused(
                            "not_frozen", "The machine isn't frozen for the move."
                        )
                    await self._store.lift_move_hold(self._factory, machine.id)
                    machine.stop_reason = None
                    self._store.start(machine, now)
                else:
                    assert record.v1_data_volume_id is not None
                    if not _box_stopped(machine):
                        # First the box stops, held stopped for the move, so
                        # nothing runs on it while its controller is revoked.
                        if machine.stop_reason in ("paused", "turned_off", "suspended"):
                            raise MigrationRefused(
                                "blocked",
                                "The person is paused, turned off or suspended.",
                            )
                        if admin_stopped(machine):
                            raise MigrationRefused(
                                "admin_stopped",
                                "An administrator holds the machine stopped.",
                            )
                        self._store.stop(machine, "migration", now)
                        record.updated_at = now
                        await session.commit()
                        return Outcome(
                            True,
                            before,
                            before,
                            "Stopping the box first; run the rollback again once "
                            "it has stopped.",
                        )
                    try:
                        await self._store.flip_back(
                            session,
                            self._factory,
                            machine,
                            owner_id,
                            self._revoke,
                            instance_id=record.v1_instance_id,
                            data_volume_id=record.v1_data_volume_id,
                            instance_type=record.v1_instance_type,
                            box_namespace=await self._box_namespace(
                                session, machine, owner_id
                            ),
                            now=now,
                        )
                    except CloudMachineConflict as error:
                        raise MigrationRefused("not_a_box", str(error)) from None
                record.step = "rolled_back"
                record.rolled_back_from = before
                record.updated_at = now
                await self._audit(
                    session,
                    operator_id,
                    owner_id,
                    machine.id,
                    ServerAuditAction.HOSTED_MIGRATION_ROLLED_BACK,
                    record,
                    extra={"from": before},
                )
                await session.commit()
        return Outcome(True, before, "rolled_back", _undo_note(before))

    async def retry(
        self, owner_id: str, *, operator_id: str, cause: str, execute: bool = False
    ) -> Outcome:
        """Start a move rolled back past its flip again, under a fresh name.

        Refused unless the move was rolled back from after its flip, that
        box's removal is confirmed gone (its namespace, claims and disk), and
        fewer than `MAX_RETRIES` retries were made; and for anything that
        would refuse a new move (the person paused or suspended, no v1 disk,
        boxes not allowed or the ceiling reached). Then the attempt goes up,
        the retry is audited with its attempt and `cause` (one of
        `RETRY_CAUSES`), and the v1 machine is frozen as a first run freezes
        it. The next flip gives the machine a box of that generation."""
        _require_v2()
        if cause not in RETRY_CAUSES:
            raise MigrationRefused(
                "bad_cause", f"The cause must be one of {sorted(RETRY_CAUSES)}."
            )
        if execute:
            self._require_key()
        plan = await self.plan(owner_id)
        refusals = [r for r in plan.refusals if r != "box_name_retired"]
        if refusals:
            raise MigrationRefused(refusals[0], f"Refused: {refusals[0]}.")
        now = self._now()
        with no_tenant():
            async with self._factory() as session:
                if execute:
                    await self._lock(session, owner_id)
                record = await session.get(
                    HostedMigration, owner_id, with_for_update=execute
                )
                if record is None or record.step != "rolled_back":
                    raise MigrationRefused(
                        "not_retryable", "Only a rolled-back move is retried."
                    )
                if not await self._past_flip(session, record):
                    raise MigrationRefused(
                        "not_retryable",
                        "The move was rolled back before its flip: run it again.",
                    )
                if record.attempt >= MAX_RETRIES:
                    raise MigrationRefused(
                        "retries_exhausted",
                        f"The move was retried {MAX_RETRIES} times: another try "
                        "is the lead's decision.",
                    )
                if await removal_state(session, record.machine_id) != "gone":
                    raise MigrationRefused(
                        "box_not_gone",
                        "The rolled-back box isn't confirmed gone yet.",
                    )
                attempt = record.attempt + 1
                if not execute:
                    await session.rollback()
                    return Outcome(
                        False,
                        "rolled_back",
                        "freezing",
                        f"Retry {attempt} of {MAX_RETRIES}: freeze the v1 machine; "
                        "the move's box gets a new name.",
                    )
                record.attempt = attempt
                await self._audit(
                    session,
                    operator_id,
                    owner_id,
                    record.machine_id,
                    ServerAuditAction.HOSTED_MIGRATION_RETRIED,
                    record,
                    extra={"cause": cause},
                )
                return await self._freeze(session, owner_id, record, operator_id, now)

    async def clean_up(
        self, owner_id: str, *, operator_id: str, execute: bool = False
    ) -> tuple[Outcome, dict[str, str | None]]:
        """After the rollback window: record that the v1 VM, disk and snapshot
        may go, and say which. Destroying them is outside Core."""
        _require_v2()
        if execute:
            self._require_key()
        now = self._now()
        with no_tenant():
            async with self._factory() as session:
                if execute:
                    await self._lock(session, owner_id)
                record = await session.get(
                    HostedMigration, owner_id, with_for_update=execute
                )
                if record is None or record.step != "done" or record.done_at is None:
                    raise MigrationRefused(
                        "not_done", "Only a finished move is cleaned up."
                    )
                if now < record.done_at + ROLLBACK_WINDOW:
                    raise MigrationRefused(
                        "window_open", "The rollback window hasn't passed yet."
                    )
                v1 = {
                    "instance_id": record.v1_instance_id,
                    "data_volume_id": record.v1_data_volume_id,
                    "snapshot_id": record.snapshot_id,
                }
                if not execute:
                    await session.rollback()
                    return Outcome(
                        False, "done", "cleaned", "Would record the clean-up."
                    ), v1
                record.step = "cleaned"
                record.updated_at = now
                await self._audit(
                    session,
                    operator_id,
                    owner_id,
                    record.machine_id,
                    ServerAuditAction.HOSTED_MIGRATION_CLEANED,
                    record,
                )
                await session.commit()
        return Outcome(True, "done", "cleaned", "Recorded."), v1

    # ── the steps' parts ─────────────────────────────────────────────────

    async def _freeze(
        self,
        session: AsyncSession,
        owner_id: str,
        record: HostedMigration | None,
        operator_id: str,
        now: datetime,
    ) -> Outcome:
        machine = await self._store.live_for_owner(session, owner_id)
        if machine is not None:
            machine = await self._store.locked(session, machine.id)
        if machine is None or machine.backend != "vm" or machine.state == "deleted":
            raise MigrationRefused("no_v1_machine", "The person has no v1 machine.")
        if machine.stop_reason in ("paused", "turned_off"):
            raise MigrationRefused("blocked", "The person is paused or turned off.")
        if admin_stopped(machine):
            raise MigrationRefused(
                "admin_stopped", "An administrator holds the machine stopped."
            )
        if machine.data_volume_id is None:
            raise MigrationRefused("no_v1_disk", "The v1 machine has no disk yet.")
        before = record.step if record else None
        if record is None:
            record = HostedMigration(owner_id=owner_id, started_at=now)
            session.add(record)
        record.machine_id = machine.id
        record.step = "freezing"
        record.rolled_back_from = None
        record.v1_instance_id = machine.instance_id
        record.v1_data_volume_id = machine.data_volume_id
        record.v1_instance_type = machine.instance_type
        record.snapshot_id = None
        record.files_copied = None
        record.bytes_copied = None
        record.symlinks_skipped = None
        record.started_at = now
        record.done_at = None
        record.updated_at = now
        self._store.stop(machine, "migration", now)
        if _frozen(machine):
            record.step = "frozen"
        await self._audit(
            session,
            operator_id,
            owner_id,
            machine.id,
            ServerAuditAction.HOSTED_MIGRATION_STARTED,
            record,
        )
        await session.commit()
        return Outcome(True, before, record.step, f"Now {record.step}.")

    async def _refusals(
        self,
        owner_id: str,
        record: HostedMigration | None,
        machine: CloudMachine | None,
        plan: Plan,
    ) -> list[str]:
        refusals: list[str] = []
        if record is not None and record.step in ("done", "cleaned"):
            return refusals
        if machine is None:
            return ["no_machine"]
        if await self._suspended(owner_id):
            # A suspended person's box never starts, so no step of a move is
            # taken for them until the suspension is lifted.
            refusals.append("suspended")
        starting = record is None or record.step == "rolled_back"
        if starting:
            if machine.backend != "vm":
                refusals.append("not_v1")
            if machine.stop_reason in ("paused", "turned_off"):
                refusals.append("blocked")
            if admin_stopped(machine):
                refusals.append("admin_stopped")
            if machine.data_volume_id is None:
                refusals.append("no_v1_disk")
            if not any(served.still_member for served in plan.workspaces):
                # A box serves one workspace the person is in: with none left,
                # there's nothing to move them into.
                refusals.append("no_workspace")
            if sum(1 for served in plan.workspaces if served.still_member) > 1:
                # A v1 machine serving several workspaces the person is still
                # in has a seat (folders, agents, logins) for each, and a box
                # serves one workspace. (A workspace they've left doesn't move
                # anyway, as before.) Its
                # files can't all go into one box without one workspace's
                # members' agents reaching another's (maybe another
                # organisation's), and copying one seat alone would lose the
                # others once the snapshot is cleaned up. So it isn't moved
                # until a second step copies each seat into its own box.
                refusals.append("several_workspaces")
            if record is not None and await self._past_flip_of(record):
                # A move rolled back past its flip named its box for removal,
                # and that box's namespace is never issued again: only a
                # retry (`retry`) starts it over, under a fresh name.
                refusals.append("box_name_retired")
        if starting or (record is not None and record.step == "snapshot"):
            if not await self._box_allowed(machine):
                refusals.append("box_not_allowed")
            if (plan.boxes_made or 0) >= self._config.hosted_box_ceiling:
                refusals.append("box_ceiling")
            # Again before the flip, for a workspace the person came back to
            # after the start (checked above when starting). `flip_to_box`
            # checks again under the machine lock.
            if not starting and sum(w.still_member for w in plan.workspaces) > 1:
                refusals.append("several_workspaces")
        if (
            record is not None
            and record.step in BEFORE_FLIP | HELD
            and machine.stop_reason not in ("migration",)
        ):
            # Something replaced the hold (an operator's pause or an
            # administrator's stop): stop here.
            refusals.append("freeze_replaced")
        return refusals

    async def _box_namespace(
        self, session: AsyncSession, machine: CloudMachine, owner_id: str
    ) -> str:
        """The machine's current box's namespace: the one its provisions
        recorded; for a box not made yet, a retried move's box-keyed one, or
        the person-keyed one a first move's box would have had."""
        if self._key is None:
            raise MigrationRefused("no_key", "The keyed-id key isn't loaded.")
        if machine.owner_id != owner_id:
            raise MigrationRefused("target_mismatch", "The box isn't this person's.")
        return await current_box_namespace(session, self._key, machine)

    async def _planned_namespace(
        self,
        session: AsyncSession,
        machine: CloudMachine,
        owner_id: str,
        attempt: int,
    ) -> str | None:
        """For the plan: the box's namespace, or the one the next flip gives
        a retried move's box. None for a first move's box not made yet: that
        is decided as it's made."""
        if self._key is None:
            return None
        if machine.backend == "box":
            return await self._box_namespace(session, machine, owner_id)
        if attempt > 0:
            return box_namespace_for(box_keyed_id_at(self._key, machine.id, attempt))
        return None

    async def _past_flip(self, session: AsyncSession, record: HostedMigration) -> bool:
        """Whether the last rollback undid a move past its flip. A record
        from before `rolled_back_from` was kept says so by its box's
        removal."""
        if record.rolled_back_from is not None:
            return record.rolled_back_from in AFTER_FLIP
        return await removal_state(session, record.machine_id) in (
            "pending",
            "claimed",
            "gone",
        )

    async def _past_flip_of(self, record: HostedMigration) -> bool:
        with no_tenant():
            async with self._factory() as session:
                return await self._past_flip(session, record)

    async def _suspended(self, owner_id: str) -> bool:
        with no_tenant():
            async with self._factory() as session:
                return await owner_suspended(session, owner_id)

    async def _machine_of(
        self, session: AsyncSession, owner_id: str, record: HostedMigration | None
    ) -> CloudMachine | None:
        if record is not None and record.step not in ("rolled_back",):
            machine = await session.get(CloudMachine, record.machine_id)
            return (
                machine
                if machine is not None and machine.owner_id == owner_id
                else None
            )
        return await self._store.live_for_owner(session, owner_id)

    async def _workspaces(self, machine_id: str, owner_id: str) -> list[WorkspacePlan]:
        found = []
        for tenant_id in await tenants_of_cloud_machine(self._factory, machine_id):
            async with tenant_session(self._factory, tenant_id) as scoped:
                row = await workspace_on(scoped, machine_id)
                if row is None:
                    continue
                member = (
                    await scoped.get(TenantMember, (tenant_id, owner_id)) is not None
                )
                agents: list[tuple[str, str]] = []
                providers: list[str] = []
                placed_on = _agents_on(row)
                if placed_on is not None:
                    agents = [
                        (agent_id, name)
                        for agent_id, name in await scoped.execute(
                            select(AgentDefinition.agent_id, Agent.name)
                            .join(
                                Agent,
                                (Agent.tenant_id == AgentDefinition.tenant_id)
                                & (Agent.id == AgentDefinition.agent_id),
                            )
                            .where(
                                AgentDefinition.tenant_id == tenant_id,
                                AgentDefinition.controller_id == placed_on,
                            )
                            .order_by(AgentDefinition.agent_id)
                        )
                    ]
                    providers = sorted(
                        await scoped.scalars(
                            select(SealedProviderLogin.provider).where(
                                SealedProviderLogin.tenant_id == tenant_id,
                                SealedProviderLogin.controller_id == placed_on,
                            )
                        )
                    )
                found.append(
                    WorkspacePlan(
                        workspace=self._keyed(KeyedIdKind.WORKSPACE, tenant_id),
                        still_member=member,
                        agents=agents,
                        providers=providers,
                    )
                )
        return found

    async def _agents_by_workspace(
        self, machine_id: str, owner_id: str
    ) -> list[tuple[str, list[str]]]:
        """Each workspace still on the machine (only where the person is a
        member, after the flip) and the person's agents placed on its
        controller, by id."""
        found = []
        for tenant_id in await tenants_of_cloud_machine(self._factory, machine_id):
            async with tenant_session(self._factory, tenant_id) as scoped:
                row = await workspace_on(scoped, machine_id)
                placed_on = None if row is None else _agents_on(row)
                if placed_on is None:
                    continue
                agent_ids = list(
                    await scoped.scalars(
                        select(AgentDefinition.agent_id)
                        .where(
                            AgentDefinition.tenant_id == tenant_id,
                            AgentDefinition.controller_id == placed_on,
                            AgentDefinition.owner_id == owner_id,
                        )
                        .order_by(AgentDefinition.agent_id)
                    )
                )
                found.append((tenant_id, agent_ids))
        return found

    async def _enrolled(self, machine_id: str, owner_id: str) -> bool:
        """Every workspace on the box has a live controller that has reported,
        and none of the person's agents there is left on a revoked controller:
        they're on the new one. Read from Core's own state."""
        tenants = await tenants_of_cloud_machine(self._factory, machine_id)
        if not tenants:
            return False
        for tenant_id in tenants:
            async with tenant_session(self._factory, tenant_id) as scoped:
                row = await workspace_on(scoped, machine_id)
                if row is None or row.controller_id is None:
                    return False
                controller = await scoped.get(AgentController, row.controller_id)
                if (
                    controller is None
                    or controller.revoked_at is not None
                    or controller.status is None
                ):
                    return False
                left_behind = await scoped.scalar(
                    select(AgentDefinition.agent_id)
                    .join(
                        AgentController,
                        (AgentController.tenant_id == AgentDefinition.tenant_id)
                        & (AgentController.id == AgentDefinition.controller_id),
                    )
                    .where(
                        AgentDefinition.tenant_id == tenant_id,
                        AgentDefinition.owner_id == owner_id,
                        AgentController.revoked_at.is_not(None),
                    )
                    .limit(1)
                )
                if left_behind is not None:
                    return False
        return True

    async def _lock(self, session: AsyncSession, owner_id: str) -> None:
        held = await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"hosted-migration:{owner_id}"},
        )
        if not held:
            raise MigrationRefused("busy", "Another run for this person is going on.")

    async def _audit(
        self,
        session: AsyncSession,
        operator_id: str,
        owner_id: str,
        machine_id: str,
        action: ServerAuditAction,
        record: HostedMigration,
        extra: dict[str, Any] | None = None,
    ) -> None:
        details: dict[str, Any] = {
            "step": record.step,
            "box": await self._box_of(session, machine_id),
            "attempt": record.attempt,
        }
        if record.step == "copied":
            details.update(
                files=record.files_copied,
                bytes=record.bytes_copied,
                symlinks_skipped=record.symlinks_skipped,
                refused=record.copy_refused,
            )
        details.update(extra or {})
        await record_server_audit_event(
            session,
            actor_user_id=operator_id,
            action=action,
            target_type="user",
            target_id=self._keyed(KeyedIdKind.USER, owner_id),
            details=details,
        )

    async def _box_of(self, session: AsyncSession, machine_id: str) -> str | None:
        """The keyed id of the machine's current box, for the audit."""
        if self._key is None:
            return None
        machine = await session.get(CloudMachine, machine_id)
        if machine is None:
            return None
        return box_keyed_id(self._key, machine)

    def _require_key(self) -> None:
        """A change is audited under the person's and box's keyed ids, so
        without the key the record would say nothing about who was moved."""
        if self._key is None:
            raise MigrationRefused(
                "no_keyed_id_key",
                "No keyed-id key is set (VISIBILITY_KEYED_ID_KEY_PATH), so the "
                "move couldn't be audited. Set it and run again.",
            )

    def _keyed(self, kind: KeyedIdKind, raw: str) -> str | None:
        return None if self._key is None else self._key.keyed_id(kind, raw)


def _require_v2() -> None:
    if not box_cluster_on():
        raise MigrationRefused("v2_off", "Hosted agents are off on this server.")


def _frozen(machine: CloudMachine) -> bool:
    return (
        machine.backend == "vm"
        and machine.desired_state == "stopped"
        and machine.state == "stopped"
        and machine.stop_reason == "migration"
    )


def _agents_on(row: Any) -> str | None:
    """The controller the owner's agents are placed on in this workspace: the
    v1 one while the move holds them, else the current one."""
    held: str | None = row.moving_from_controller_id
    return held if held is not None else row.controller_id


def _box_stopped(machine: CloudMachine) -> bool:
    return (
        machine.backend == "box"
        and machine.desired_state == "stopped"
        and machine.state == "stopped"
        and machine.stop_reason == "migration"
    )


def _require_box_of(
    machine: CloudMachine | None, owner_id: str, record: HostedMigration
) -> None:
    if (
        machine is None
        or machine.id != record.machine_id
        or machine.owner_id != owner_id
        or machine.backend != "box"
    ):
        raise MigrationRefused("target_mismatch", "The box isn't this person's.")


def _check_copy(
    copied: CopyReport | None,
    record: HostedMigration,
    machine: CloudMachine,
    owner_id: str,
    workspaces: set[str],
) -> None:
    """The copy went into this person's own box, the one the move recorded,
    for exactly the workspaces the manifest named, and its counts
    are plausible."""
    if copied is None:
        raise MigrationRefused("copy_needed", "Give the copy job's report.")
    if copied.machine_id != record.machine_id:
        raise MigrationRefused("target_mismatch", "The copy went to another box.")
    _require_box_of(machine, owner_id, record)
    if not _box_stopped(machine):
        # Only into a box held stopped: never files under a running agent.
        raise MigrationRefused("not_held", "The box isn't held stopped for the copy.")
    if (
        not isinstance(copied.workspaces, tuple)
        or not all(isinstance(tenant, str) for tenant in copied.workspaces)
        or len(set(copied.workspaces)) != len(copied.workspaces)
        or set(copied.workspaces) != workspaces
    ):
        # Not a workspace the person has left, nor one the box doesn't serve.
        raise MigrationRefused(
            "target_mismatch", "The copy's workspaces aren't the manifest's."
        )
    for value, ceiling in (
        (copied.files, MAX_FILES),
        (copied.bytes, MAX_BYTES),
        (copied.symlinks_skipped, MAX_FILES),
        (copied.refused, MAX_FILES),
        (copied.checksum_mismatches, MAX_FILES),
        (copied.seconds, MAX_COPY_SECONDS),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= ceiling
        ):
            raise MigrationRefused(
                "bad_report", "The copy report's counts aren't valid."
            )
    if copied.checksum_mismatches != 0:
        raise MigrationRefused(
            "checksum_mismatch", "Files didn't match their checksums: not verified."
        )
    if (
        not isinstance(copied.source_volume_id, str)
        or not VOLUME_ID.match(copied.source_volume_id)
        or copied.source_volume_id == record.v1_data_volume_id
    ):
        # A volume made from the snapshot, never the v1 disk itself.
        raise MigrationRefused("bad_report", "The copy's source volume isn't valid.")


def _next(record: HostedMigration | None, refusals: list[str]) -> str:
    if refusals == ["box_name_retired"]:
        return (
            "Nothing: box_name_retired. Once the rolled-back box is confirmed "
            "gone, retry the move (`retry`)."
        )
    if "several_workspaces" in refusals:
        return (
            "Nothing: " + ", ".join(refusals) + ". This v1 machine serves more "
            "than one workspace, and a box serves one: it moves once each "
            "workspace's files can go to that workspace's own box."
        )
    if refusals:
        return "Nothing: " + ", ".join(refusals) + "."
    step = None if record is None else record.step
    return {
        None: "Freeze: stop the v1 machine for the move.",
        "rolled_back": "Freeze again: stop the v1 machine for a new move.",
        "freezing": "Wait for the v1 machine to stop, then mark it frozen.",
        "frozen": "Record the v1 disk's snapshot id.",
        "snapshot": "Turn the machine into a box; the v1 controllers are revoked.",
        "flipped": "Wait for the box's first start, then hold it stopped.",
        "holding": "Wait for the box to stop.",
        "held": "Run the copy job, then record its report.",
        "copy_failed": "Run the copy job again, then record its report.",
        "copied": "Release the box: it starts, enrols, and the agents move to it.",
        "released": "Wait for the box's controllers to enrol, then finish.",
        "done": "Nothing: the move is done. Clean up after the rollback window.",
        "cleaned": "Nothing: the move is done and cleaned up.",
    }.get(step, "Nothing.")


def _undo_note(step: str) -> str:
    if step in BEFORE_FLIP:
        return "Unfreeze the v1 machine and start it."
    return (
        "Stop the box, then turn it back into the v1 machine, on its own disk, "
        "and start it."
    )


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# ── an account's deletion ────────────────────────────────────────────────

# A move under way: its v1 machine is frozen for a rollback, or its box is
# being copied into. Deleting either would break the move or leave a copy.
MOVE_FINISHED_STEPS = frozenset({"done", "rolled_back", "cleaned"})


async def moving_refusals(session: AsyncSession, owner_ids: set[str]) -> list[str]:
    """One refusal for each of `owner_ids` whose move to a box is under way.
    For a caller about to tear the accounts' machines down. Names the step,
    never the person."""
    if not owner_ids:
        return []
    with no_tenant():
        steps = list(
            await session.scalars(
                select(HostedMigration.step)
                .where(
                    HostedMigration.owner_id.in_(owner_ids),
                    HostedMigration.step.not_in(MOVE_FINISHED_STEPS),
                )
                .order_by(HostedMigration.owner_id)
            )
        )
    return [
        f"A move to a cloud box is under way (step {step}). It has to finish "
        "or be rolled back first, then the deletion can run again."
        for step in steps
    ]


def leftovers_of(record: HostedMigration) -> dict[str, str | None]:
    """What a finished move left outside Core, by kind: the v1 machine, its
    disk, the snapshot and the copy's volume. Every finished step counts,
    `cleaned` too: the clean-up records only that the rollback window
    passed. The hand-over and a deletion's confirm dialog both read this."""
    if record.step not in MOVE_FINISHED_STEPS:
        return {}
    return {
        "instance_id": record.v1_instance_id,
        "data_volume_id": record.v1_data_volume_id,
        "snapshot_id": record.snapshot_id,
        "copy_source_volume_id": record.copy_source_volume_id,
    }


async def hand_over_leftovers(
    session: AsyncSession, owner_id: str, actor_id: str | None
) -> bool:
    """Before an account's rows go: hand its finished move's v1 machine, disk,
    snapshot and copy volume, which live outside Core, to the operator, and
    delete the move's row, which would otherwise hold the machine row the
    deletion removes. True when there was a row. Adds to `session`; the caller
    commits.

    It writes `hosted.migration_leftovers`, naming only the cloud resources
    and the machine (never the person), and logs a fixed warning that the
    operator's alert reads, so a copy of the person's files doesn't outlive
    the account unnoticed. A `cleaned` move too: the clean-up records only
    that the rollback window passed, and the destroying is done outside
    Core, so nothing here says it happened. Safe to call again: the row is
    gone after the first. A move under way is refused before this
    (`moving_refusals`); called on one anyway, it raises."""
    with no_tenant():
        record = await session.get(HostedMigration, owner_id, with_for_update=True)
        if record is None:
            return False
        if record.step not in MOVE_FINISHED_STEPS:
            raise MigrationRefused(
                "moving", "A move under way can't be handed over; refuse it first."
            )
        leftovers = leftovers_of(record)
        if any(leftovers.values()):
            await record_server_audit_event(
                session,
                actor_user_id=actor_id,
                action=ServerAuditAction.HOSTED_MIGRATION_LEFTOVERS,
                target_type="cloud_machine",
                target_id=record.machine_id,
                details={
                    "machine_id": record.machine_id,
                    "step": record.step,
                    "attempt": record.attempt,
                    **leftovers,
                },
            )
            # A fixed line, the alert's: the resources are in the audit event.
            logger.warning(
                "Hosted migration leftovers to destroy: a deleted account's v1 "
                "machine, disk or snapshot (operator audit hosted.migration_leftovers)"
            )
        await session.delete(record)
        await session.flush()
    return True


# ── the leftovers queue ──────────────────────────────────────────────────

# An item is open from its `hosted.migration_leftovers` event until a later
# `hosted.migration_leftovers_destroyed` for the same machine. The operator
# is alerted after a day, and critically past the 7 days the person is told.
LEFTOVERS_WARN_AFTER = timedelta(days=1)
LEFTOVERS_DEADLINE = timedelta(days=7)


@dataclass(frozen=True)
class Leftovers:
    machine_id: str
    handed_over_at: datetime
    resources: dict[str, str | None]


async def open_leftovers(session: AsyncSession) -> list[Leftovers]:
    """The leftovers handed over and not yet recorded destroyed, oldest first."""
    with no_tenant():
        rows = list(
            await session.scalars(
                select(ServerAuditEvent)
                .where(
                    ServerAuditEvent.action.in_(
                        (
                            ServerAuditAction.HOSTED_MIGRATION_LEFTOVERS.value,
                            ServerAuditAction.HOSTED_MIGRATION_LEFTOVERS_DESTROYED.value,
                        )
                    ),
                    ServerAuditEvent.target_type == "cloud_machine",
                )
                .order_by(ServerAuditEvent.occurred_at, ServerAuditEvent.id)
            )
        )
    items: dict[str, Leftovers] = {}
    for row in rows:
        machine_id = str(row.target_id)
        if row.action == ServerAuditAction.HOSTED_MIGRATION_LEFTOVERS.value:
            details = row.details or {}
            items[machine_id] = Leftovers(
                machine_id,
                row.occurred_at,
                {
                    name: details.get(name)
                    for name in (
                        "instance_id",
                        "data_volume_id",
                        "snapshot_id",
                        "copy_source_volume_id",
                    )
                },
            )
        else:
            items.pop(machine_id, None)
    return sorted(items.values(), key=lambda item: item.handed_over_at)


async def list_leftovers(
    factory: async_sessionmaker[AsyncSession],
) -> list[Leftovers]:
    """`open_leftovers` on a session of its own, for the operator's command."""
    with no_tenant():
        async with factory() as session:
            return await open_leftovers(session)


async def record_leftovers_destroyed(
    factory: async_sessionmaker[AsyncSession],
    machine_id: str,
    *,
    operator_id: str,
    execute: bool = False,
) -> Leftovers:
    """Record that the operator destroyed a machine's leftovers and read each
    back as gone, which takes the item off the queue. Refused for a machine
    with no open item. A dry run unless `execute`."""
    with no_tenant():
        async with factory() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:name))"),
                {"name": "switch-migration-leftovers"},
            )
            item = next(
                (
                    i
                    for i in await open_leftovers(session)
                    if i.machine_id == machine_id
                ),
                None,
            )
            if item is None:
                raise MigrationRefused(
                    "no_leftovers", "That machine has no leftovers waiting."
                )
            if not execute:
                return item
            await record_server_audit_event(
                session,
                actor_user_id=operator_id,
                action=ServerAuditAction.HOSTED_MIGRATION_LEFTOVERS_DESTROYED,
                target_type="cloud_machine",
                target_id=machine_id,
                details={"machine_id": machine_id, **item.resources},
            )
            await session.commit()
    return item


async def leftovers_alerts(
    factory: async_sessionmaker[AsyncSession], key: KeyedIdKey, now: datetime
) -> None:
    """Raise A15 for each item open over a day and A16 for each past its 7
    days, by the machine's keyed id, and clear either once it no longer
    holds. An alert that fails is logged and the rest carry on."""
    conditions = (Condition.V1_LEFTOVERS_WAITING, Condition.V1_LEFTOVERS_OVERDUE)
    with no_tenant():
        async with factory() as session:
            items = await open_leftovers(session)
            raised = {
                (alert.condition, alert.target_id)
                for alert in await open_alerts(session, conditions)
            }
    wanted: set[tuple[Condition, str]] = set()
    for item in items:
        target = key.keyed_id(KeyedIdKind.MACHINE, item.machine_id)
        age = now - item.handed_over_at
        if age > LEFTOVERS_WARN_AFTER:
            wanted.add((Condition.V1_LEFTOVERS_WAITING, target))
        if age > LEFTOVERS_DEADLINE:
            wanted.add((Condition.V1_LEFTOVERS_OVERDUE, target))
    changes = [(c, t, True) for c, t in wanted - raised] + [
        (c, t, False) for c, t in raised - wanted
    ]
    for condition, target, on in changes:
        try:
            await apply_alert(factory, Verdict(condition, target, on, None), now)
        except Exception:  # noqa: BLE001 -- the rest carry on
            logger.exception("Could not update a v1 leftovers alert")

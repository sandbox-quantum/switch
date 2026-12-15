"""Getting boxes onto a new box image: put to sleep while quiet, woken on it.

The box operator updates a box's image only while it's asleep. A box that
sleeps on its own is moved then; one that stays awake would never be. So Core
puts a box behind the target to sleep (`idle`) itself, and once the operator
has moved it, wakes it again on the new image:

- At its first quiet spell: no turn running on it and none for `TURN_QUIET`,
  sessions open or not, and awake for at least that long, so a box a message
  has just woken isn't stopped before its turn starts.
- From its update's deadline (`DEADLINES`, by urgency: `critical` at once,
  `high` within 4 hours, `low` within 2 days), as soon as no turn is
  running; a turn still running `CUT_IN` past the deadline is cut off. For
  `high` and `low` the owner is told `STOP_NOTICE` before.

Nothing is stopped while the operator holds its rollout, nor a box the
operator wouldn't move yet: an operator that reports which boxes it would
move now (`movable`, a canary-first rollout still on its canaries, say)
has only those stopped, so a box waiting its turn isn't stopped and woken
again on its old image at every quiet spell. An operator that doesn't say
has every box behind stopped. A box put to sleep
for an update is woken once it reports the new image; one a message woke in
the meantime is left be, and stopped again at its next quiet spell if it
still runs the old one. A box that slept on its own isn't woken. The target
is the configured update (`HOSTED_BOX_UPDATE`) for its image, or the
operator's own reported target as `low`, from when it first reported it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.id_lists import any_of
from switch_core.db.models import (
    AgentDefinition,
    AgentSessionActivityItem,
    CloudMachine,
)
from switch_core.db.stores.box_update_store import (
    BoxUpdateRecord,
    owed_wakes,
    record_notified,
    record_stopped,
    record_woken,
    update_records,
)
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineConflict,
    CloudMachineStore,
    WorkspaceOnMachine,
    idle_sleeping,
    workspaces_of,
    workspaces_on_many,
)
from switch_core.db.stores.hosted_pool_store import operator
from switch_core.gateway.cloud_controllers import FRESH_HEARTBEAT, controller_reports
from switch_core.observability.hosted import record_machine_event
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.box_facts import BOX_KEY
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import box_namespace_for

if TYPE_CHECKING:
    from switch_core.config import HostedBoxUpdate
    from switch_core.visibility.keyed_id import KeyedIdKey

logger = logging.getLogger(__name__)

Severity = Literal["critical", "high", "low"]

#: How long a box may stay awake on an older image, by its update's urgency,
#: counted from when the update was published.
DEADLINES: dict[Severity, timedelta] = {
    "critical": timedelta(0),
    "high": timedelta(hours=4),
    "low": timedelta(days=2),
}

#: How long before an update's deadline the owner is told: an update whose
#: deadline is sooner than that (`critical`) tells nobody.
STOP_NOTICE = timedelta(hours=1)
#: How long past the deadline a running turn is waited for before the box is
#: stopped anyway.
CUT_IN = timedelta(minutes=15)
#: A box behind is put to sleep once no turn has run on it, and it has been
#: awake, this long.
TURN_QUIET = timedelta(minutes=5)
#: A turn its host left `running` this long unchanged is a host that died
#: mid-turn (`session_activity`'s orphan sweep ends it later), not one running.
TURN_STALE = timedelta(minutes=30)
#: The operator's reported target is followed only while it is reporting.
OPERATOR_FRESH = timedelta(minutes=5)
#: What the operator says holds its rollout: no box is stopped for it then.
ROLLOUT_HELD = frozenset({"paused", "stopped_box_not_ready"})


@dataclass(frozen=True)
class UpdateTarget:
    """`image` is a pinned image (`name@sha256:…`), or the operator's short
    digest (`sha256:` and its first 12 hex characters); `published_at` is
    what its deadline counts from."""

    image: str
    severity: Severity
    published_at: datetime

    @classmethod
    def from_config(cls, update: HostedBoxUpdate | None) -> UpdateTarget | None:
        """The target `HOSTED_BOX_UPDATE` names, or None without one."""
        if update is None:
            return None
        return cls(update.image, update.urgency, update.published_at)

    def runs(self, digest: str) -> bool:
        """Whether a box reporting `digest` (`sha256:…`) runs this image."""
        return digest.startswith(digest_of(self.image))

    def deadline(self) -> datetime:
        return self.published_at + DEADLINES[self.severity]

    def tells_owners(self) -> bool:
        return DEADLINES[self.severity] > STOP_NOTICE


Due = Literal["none", "notify", "stop"]


def due(target: UpdateTarget, now: datetime, notified_at: datetime | None) -> Due:
    """What a box still awake on an older image is due now, quiet or not: its
    owner told from `STOP_NOTICE` before the deadline, where the update tells
    owners; from the deadline, a stop (`may_stop` decides whether now)."""
    deadline = target.deadline()
    if now >= deadline:
        return "stop"
    if target.tells_owners() and notified_at is None and now >= deadline - STOP_NOTICE:
        return "notify"
    return "none"


@dataclass(frozen=True)
class TurnActivity:
    """The turns on a box's agents, as their session hosts reported them."""

    running: bool
    last_at: datetime | None


async def turn_activities(
    session_factory: async_sessionmaker[AsyncSession],
    served: Mapping[str, list[WorkspaceOnMachine]],
    now: datetime,
) -> dict[str, TurnActivity]:
    """For each machine in `served` (its workspaces, as `workspaces_on_many`
    read them), whether a turn runs on its agents, in every workspace it
    serves, and when one last changed. A turn left `running` for
    `TURN_STALE` isn't counted as running, only as the last activity. Each
    workspace bound once, and the turns of every machine's agents there
    read in one statement, by controller."""
    on: dict[str, dict[str, list[str]]] = {}
    for machine_id, workspaces in served.items():
        for workspace in workspaces:
            if workspace.controller_id is not None:
                on.setdefault(workspace.tenant_id, {}).setdefault(
                    workspace.controller_id, []
                ).append(machine_id)
    running: set[str] = set()
    last: dict[str, datetime] = {}
    for tenant_id, machines_of in on.items():
        busy = AgentSessionActivityItem.status.in_(("queued", "running")) & (
            AgentSessionActivityItem.updated_at > now - TURN_STALE
        )
        with tenant_scope(tenant_id):
            async with session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            AgentDefinition.controller_id,
                            func.max(AgentSessionActivityItem.updated_at),
                            func.count().filter(busy),
                        )
                        .select_from(AgentSessionActivityItem)
                        .join(
                            AgentDefinition,
                            (
                                AgentDefinition.tenant_id
                                == AgentSessionActivityItem.tenant_id
                            )
                            & (
                                AgentDefinition.agent_id
                                == AgentSessionActivityItem.agent_id
                            ),
                        )
                        .where(
                            AgentSessionActivityItem.tenant_id == tenant_id,
                            AgentDefinition.tenant_id == tenant_id,
                            any_of(AgentDefinition.controller_id, list(machines_of)),
                            AgentSessionActivityItem.kind == "turn",
                        )
                        .group_by(AgentDefinition.controller_id)
                    )
                ).all()
                await session.commit()
        for controller_id, latest, count in rows:
            for machine_id in machines_of.get(controller_id, []):
                if count:
                    running.add(machine_id)
                if latest is not None and (
                    machine_id not in last or latest > last[machine_id]
                ):
                    last[machine_id] = latest
    return {
        machine_id: TurnActivity(machine_id in running, last.get(machine_id))
        for machine_id in served
    }


async def turn_activity(
    session_factory: async_sessionmaker[AsyncSession], machine_id: str, now: datetime
) -> TurnActivity:
    """`turn_activities` for one box."""
    served = await workspaces_on_many(session_factory, [machine_id])
    return (await turn_activities(session_factory, served, now))[machine_id]


def quiet(machine: CloudMachine, turns: TurnActivity, now: datetime) -> bool:
    """Whether a box may be put to sleep for an update by default: every
    controller on it reporting, each up for `TURN_QUIET`, and no turn running
    or run for that long. A controller that doesn't say when it started, or
    a box nothing reports for, isn't known to be quiet."""
    reports = controller_reports(machine).values()
    if not reports or turns.running:
        return False
    for report in reports:
        started = report.get("started_at")
        if (
            not isinstance(started, str)
            or now - datetime.fromisoformat(report["at"]) > FRESH_HEARTBEAT
            or now - datetime.fromisoformat(started) < TURN_QUIET
        ):
            return False
    return turns.last_at is None or now - turns.last_at >= TURN_QUIET


def may_stop(target: UpdateTarget, turns: TurnActivity, now: datetime) -> bool:
    """Whether a box past its update's deadline may be put to sleep now: once
    no turn is running, or regardless `CUT_IN` past the deadline."""
    deadline = target.deadline()
    if now < deadline:
        return False
    return not turns.running or now >= deadline + CUT_IN


async def stop_for_update(
    session: AsyncSession,
    machine_id: str,
    allowed: Callable[[CloudMachine], bool],
    now: datetime,
) -> bool:
    """Put an awake box to sleep (`idle`) for its update when `allowed` says
    so, read again under the machine's lock: the next message wakes it as
    usual. Never replaces a stop that holds the box (a pause, a suspension,
    an administrator's, a turn-off, a move): `stop` leaves those. True when
    the box was set to stop. The caller commits."""
    store = CloudMachineStore()
    machine = await store.locked(session, machine_id)
    if machine is None or not stoppable(machine, allowed):
        return False
    store.stop(machine, "idle", now)
    return machine.desired_state == "stopped"


def stoppable(machine: CloudMachine, allowed: Callable[[CloudMachine], bool]) -> bool:
    """Whether `stop_for_update` would put the machine to sleep, as it reads
    now: an awake box, and `allowed` says so."""
    return (
        machine.backend == "box"
        and machine.state != "deleted"
        and machine.desired_state == "running"
        and allowed(machine)
    )


def wake_may_change(machine: CloudMachine | None, target: UpdateTarget) -> bool:
    """Whether `wake_after_update` could do anything for a box owed a wake,
    as the pass read its row: wake it, now it runs the target, or record its
    wake no longer owed (gone, awake, or held by another stop). A box still
    asleep for its update on an older image, it leaves as it is."""
    if machine is None or machine.state == "deleted" or not idle_sleeping(machine):
        return True
    running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
    return isinstance(running, str) and target.runs(running)


async def wake_after_update(
    session: AsyncSession, machine_id: str, target: UpdateTarget, now: datetime
) -> bool:
    """Wake a box put to sleep for its update once it reports the target
    image, read again under its lock. Its wake is no longer owed once it's
    woken, awake already (a message woke it), held by another stop, or gone.
    True when it was woken. The caller commits."""
    store = CloudMachineStore()
    machine = await store.locked(session, machine_id)
    if machine is None or machine.state == "deleted" or not idle_sleeping(machine):
        await record_woken(session, machine_id, target.image, now)
        return False
    running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
    if not isinstance(running, str) or not target.runs(running):
        return False
    try:
        store.start(machine, now)
    except CloudMachineConflict:
        return False
    await record_woken(session, machine_id, target.image, now)
    record_machine_event(session, "woken", "update", machine.backend)
    return True


# ── The sweep ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PendingBox:
    """An awake box still on an older image than the target."""

    machine_id: str
    owner_id: str
    tenant_id: str


@dataclass(frozen=True)
class Pending:
    """The current target, None without one; the awake boxes behind it;
    whether the operator holds its rollout, when no box is stopped by default;
    and what each box behind serves, as read to find them, by machine id, so
    the pass reads their turns without reading that again."""

    target: UpdateTarget | None
    boxes: list[PendingBox]
    held: bool
    served: Mapping[str, list[WorkspaceOnMachine]]


class PendingUpdates(Protocol):
    """Where the sweep learns the current target and which awake boxes are
    behind it."""

    async def read(self, now: datetime) -> Pending: ...


def digest_of(image: str) -> str:
    """The `sha256:…` digest of a pinned image (`name@sha256:…`), as the
    scaler reports a box's (`heartbeat["box"]["image"]`)."""
    return image.rsplit("@", 1)[-1]


@dataclass(frozen=True)
class OperatorTarget:
    """What the box operator last reported of its rollout: its target, by its
    short digest (None when it hasn't reported one lately), whether it holds
    the rollout, and the box namespaces it would move now if they were
    asleep (None from an operator that doesn't say)."""

    target: UpdateTarget | None
    held: bool = False
    movable: frozenset[str] | None = None


async def operator_target(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> OperatorTarget:
    """The box operator's last rollout report (`OperatorTarget`)."""
    with no_tenant():
        async with session_factory() as session:
            report = await operator(session)
            await session.commit()
    if report is None or now - report.seen_at > OPERATOR_FRESH:
        return OperatorTarget(None)
    rollout = report.rollout or {}
    short = rollout.get("image")
    if not isinstance(short, str):
        return OperatorTarget(None)
    held = bool(ROLLOUT_HELD & set(rollout.get("blocked") or []))
    since = report.rollout_target_since or report.seen_at
    movable = rollout.get("movable")
    return OperatorTarget(
        UpdateTarget(f"sha256:{short}", "low", since),
        held,
        frozenset(ns for ns in movable if isinstance(ns, str))
        if isinstance(movable, list)
        else None,
    )


@dataclass(frozen=True)
class StoredPendingUpdates:
    """The awake boxes behind the configured target, or the operator's, from
    the digest the box scaler last reported for each
    (`heartbeat["box"]["image"]`). A box with no digest reported yet isn't
    counted: what it runs isn't known. Each box's workspace for the notice is
    the one it serves."""

    session_factory: async_sessionmaker[AsyncSession]
    target: UpdateTarget | None
    # Turns a box's id into its namespace, to match the operator's `movable`;
    # without it every box behind counts, as from an operator that doesn't say.
    key: KeyedIdKey | None = None

    async def read(self, now: datetime) -> Pending:
        reported = await operator_target(self.session_factory, now)
        target, held = reported.target, reported.held
        movable = reported.movable if self.key is not None else None
        # The configured update is for its own image: once the operator's
        # target has moved on to another, it no longer applies.
        if self.target is not None and (
            target is None
            or digest_of(self.target.image).startswith(digest_of(target.image))
        ):
            target = self.target
        if target is None:
            return Pending(None, [], False, {})
        with no_tenant():
            async with self.session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            CloudMachine.id,
                            CloudMachine.owner_id,
                            CloudMachine.heartbeat,
                            CloudMachine.box_generation,
                        ).where(
                            CloudMachine.backend == "box",
                            CloudMachine.state != "deleted",
                            CloudMachine.desired_state == "running",
                        )
                    )
                ).all()
                await session.commit()
        candidates: list[tuple[str, str]] = []
        for machine_id, owner_id, heartbeat, generation in rows:
            running = ((heartbeat or {}).get(BOX_KEY) or {}).get("image")
            if not isinstance(running, str) or target.runs(running):
                continue
            if movable is not None and self.key is not None:
                namespace = box_namespace_for(
                    box_keyed_id_at(self.key, machine_id, generation or 0)
                )
                if namespace not in movable:
                    continue  # its turn hasn't come: stopping it moves nothing
            candidates.append((machine_id, owner_id))
        served = await workspaces_on_many(
            self.session_factory, [machine_id for machine_id, _ in candidates]
        )
        behind = [
            PendingBox(machine_id, owner_id, served[machine_id][0].tenant_id)
            for machine_id, owner_id in candidates
            if served[machine_id]
        ]
        return Pending(target, behind, held, served)


#: The turns on each box (`turn_activities`, the session factory bound), from
#: what each serves, by machine id, as of now: one read for every box in a pass.
TurnsOf = Callable[
    [Mapping[str, list[WorkspaceOnMachine]], datetime],
    Awaitable[Mapping[str, TurnActivity]],
]

#: The owner notice (`box_update_notice.notify_box_update`, the session factory
#: and mailer bound): called after the sweep has committed, holding nothing.
NotifyOwner = Callable[..., Awaitable[None]]


@dataclass
class SweepResult:
    notified: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)
    # Due a stop, not stopped yet: a turn running, or not quiet long enough.
    # Asked again next pass.
    waiting: list[str] = field(default_factory=list)
    woken: list[str] = field(default_factory=list)


async def _record(
    session: AsyncSession,
    action: ServerAuditAction,
    box: PendingBox,
    target: UpdateTarget,
    stop_at: datetime,
) -> None:
    await record_server_audit_event(
        session,
        actor_user_id=None,
        action=action,
        target_type="cloud_machine",
        target_id=box.machine_id,
        details={
            "machine_id": box.machine_id,
            "image": target.image,
            "severity": target.severity,
            "stop_at": stop_at.isoformat(),
        },
    )


def stop_at(target: UpdateTarget, action: Due, now: datetime) -> datetime:
    """The stop a box was put to sleep for, as its audit event says: the
    deadline's, or now for a quiet box not yet due."""
    return target.deadline() if action == "stop" else now


async def _notify_if_due(
    session_factory: async_sessionmaker[AsyncSession],
    box: PendingBox,
    record: BoxUpdateRecord | None,
    target: UpdateTarget,
    notify: NotifyOwner,
    now: datetime,
    result: SweepResult,
) -> Due:
    """Tell the owner of the stop an update's deadline brings, once, when
    due and the update tells owners: recorded first, so the notice goes at
    most once per box and image. At the deadline, one never told is told
    first. `record` is what was done about the box's update, read for every
    box at the start of the pass."""
    told = None if record is None else record.notified_at
    action = due(target, now, told)
    deadline = target.deadline()
    if action == "none" or told is not None or not target.tells_owners():
        return action
    with no_tenant():
        async with session_factory() as session:
            # One notice per box and image: another process that got here
            # first has sent it, so this one doesn't.
            first = await record_notified(
                session, box.machine_id, target.image, target.severity, deadline, now
            )
            if first:
                await _record(
                    session,
                    ServerAuditAction.HOSTED_BOX_UPDATE_NOTIFIED,
                    box,
                    target,
                    deadline,
                )
            await session.commit()
    if first:
        result.notified.append(box.machine_id)
        try:
            await notify(
                owner_id=box.owner_id,
                tenant_id=box.tenant_id,
                severity=target.severity,
                stop_at=deadline,
            )
        except Exception as exc:
            # The type only: a notice's message names the person.
            logger.error(
                "Box update notice failed for machine %s (%s)",
                box.machine_id,
                type(exc).__name__,
            )
    return action


async def sweep_box_updates(
    session_factory: async_sessionmaker[AsyncSession],
    pending: PendingUpdates,
    turns_of: TurnsOf,
    notify: NotifyOwner,
    now: datetime,
) -> SweepResult:
    """One pass over the boxes behind the current update: each put to sleep
    when its update allows (the module's rules), its owner told first where
    a deadline brings the stop, then every box put to sleep for the update
    woken once it runs the new image. A notice that fails is logged, never
    retried, and never holds the stop. What every box's decision rests on
    (its update record and its machine row in one statement for all of
    them, its turns in one a workspace, from what each serves as `pending`
    read it) is read before any is locked; only a box that may be stopped is
    then locked, and decided again under its lock.
    Each box in transactions of its own, so one failing leaves the rest."""
    result = SweepResult()
    found = await pending.read(now)
    target = found.target
    if target is None:
        return result
    # Nothing is stopped while the operator holds its rollout: it wouldn't
    # move them.
    boxes = [] if found.held else found.boxes
    ids = [box.machine_id for box in boxes]
    records: dict[str, BoxUpdateRecord] = {}
    machines: dict[str, CloudMachine] = {}
    activity: Mapping[str, TurnActivity] = {}
    if boxes:
        with no_tenant():
            async with session_factory() as session:
                records = await update_records(session, ids, target.image)
                machines = {
                    machine.id: machine
                    for machine in await session.scalars(
                        select(CloudMachine).where(any_of(CloudMachine.id, ids))
                    )
                }
                await session.commit()
        activity = await turns_of(
            {machine_id: found.served.get(machine_id, []) for machine_id in ids}, now
        )
    for box in boxes:
        try:
            action = await _notify_if_due(
                session_factory,
                box,
                records.get(box.machine_id),
                target,
                notify,
                now,
                result,
            )
            early = activity[box.machine_id]

            def allowed_as_read(
                machine: CloudMachine, turns: TurnActivity = early
            ) -> bool:
                return may_stop(target, turns, now) or quiet(machine, turns, now)

            # The pass's first read only skips a box: one it would stop is
            # decided again under its lock, on its turns read then, so a turn
            # that started since is never cut.
            seen = machines.get(box.machine_id)
            if seen is None or not stoppable(seen, allowed_as_read):
                result.waiting.append(box.machine_id)
                continue
            with no_tenant():
                async with session_factory() as session:
                    locked = await CloudMachineStore().locked(session, box.machine_id)
                    fresh = (
                        await turns_of(
                            {
                                box.machine_id: []
                                if locked is None
                                else await workspaces_of(session_factory, locked)
                            },
                            now,
                        )
                    )[box.machine_id]

                    def allowed(
                        machine: CloudMachine, turns: TurnActivity = fresh
                    ) -> bool:
                        return may_stop(target, turns, now) or quiet(
                            machine, turns, now
                        )

                    if await stop_for_update(session, box.machine_id, allowed, now):
                        await record_stopped(
                            session, box.machine_id, target.image, target.severity, now
                        )
                        await _record(
                            session,
                            ServerAuditAction.HOSTED_BOX_UPDATE_STOPPED,
                            box,
                            target,
                            stop_at(target, action, now),
                        )
                        record_machine_event(session, "stopped", "update", "box")
                        result.stopped.append(box.machine_id)
                    else:
                        result.waiting.append(box.machine_id)
                    await session.commit()
        except Exception as exc:
            logger.error(
                "Box update sweep failed for machine %s (%s)",
                box.machine_id,
                type(exc).__name__,
            )
    with no_tenant():
        async with session_factory() as session:
            owed = await owed_wakes(session, target.image)
            asleep = {
                machine.id: machine
                for machine in await session.scalars(
                    select(CloudMachine).where(any_of(CloudMachine.id, owed))
                )
            }
            await session.commit()
    for machine_id in owed:
        # Still asleep on its old image: nothing to do until the operator has
        # moved it, so it isn't locked to be asked.
        if not wake_may_change(asleep.get(machine_id), target):
            continue
        try:
            with no_tenant():
                async with session_factory() as session:
                    if await wake_after_update(session, machine_id, target, now):
                        result.woken.append(machine_id)
                    await session.commit()
        except Exception as exc:
            logger.error(
                "Box update wake failed for machine %s (%s)",
                machine_id,
                type(exc).__name__,
            )
    return result


def box_update_pass(
    session_factory: async_sessionmaker[AsyncSession],
    target: UpdateTarget | None,
    notify: NotifyOwner,
    key: KeyedIdKey | None = None,
) -> Callable[[datetime], Awaitable[SweepResult]]:
    """The sweep as one step of the hosted sweep's pass (`after`): against the
    configured target, or the operator's, and the boxes the scaler reports
    behind it (only those the operator would move now, when it says, and
    `key` turns them into its namespaces)."""
    pending = StoredPendingUpdates(session_factory, target, key)

    async def turns_of(
        served: Mapping[str, list[WorkspaceOnMachine]], now: datetime
    ) -> dict[str, TurnActivity]:
        return await turn_activities(session_factory, served, now)

    async def run(now: datetime) -> SweepResult:
        return await sweep_box_updates(session_factory, pending, turns_of, notify, now)

    return run

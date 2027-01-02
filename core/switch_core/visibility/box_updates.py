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
  running, once its notice time is set (`stop_deadline`); a turn still
  running `CUT_IN` past that is cut off. For `high` and `low` the notice
  time is `STOP_NOTICE` before the deadline, when the owner is emailed
  (once per box and update, as before), and the stop never comes sooner
  than `STOP_NOTICE` after it. For `critical` nobody is emailed: the notice
  time is when Core first finds the box due, so a running turn gets
  `CUT_IN` from then. A box past its deadline with no notice time gets one
  first. Each generation of the rollout (a hold and resume, as the operator
  counts them) sets every box's turn and notice time again, as does a
  notice time older than `NOTICE_STALE`; neither sends another email.

Nothing is stopped while the operator holds its rollout, nor while an
operator that has named its movable boxes before is quiet or reports
without them (`MOVABLE_GRACE`), whatever the urgency: no box is known to be
movable then. Nor is a box the operator wouldn't move yet: an operator that reports which boxes it would
move now (`movable`: one held up by an awake box, say, or an operator from
before still on its canaries)
has only those stopped, so a box waiting its turn isn't stopped and woken
again on its old image at every quiet spell. An operator that doesn't say
has every box behind stopped. A box put to sleep
for an update is woken once it reports the new image (or, when a newer
target has replaced the one it was stopped for, either of them); one a
message woke in the meantime is left be, and stopped again at its next quiet spell if it
still runs the old one. A box that slept on its own isn't woken. The target
is the configured update (`HOSTED_BOX_UPDATE`) for its image, or the
operator's own reported target as `low`, from when it first reported it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.id_lists import any_of
from switch_core.db.models import (
    AgentDefinition,
    AgentSessionActivityItem,
    CloudMachine,
    HostedOperatorReport,
)
from switch_core.db.models import BoxUpdateRecord as BoxUpdateRow
from switch_core.db.stores.box_update_store import (
    BoxUpdateRecord,
    SeenTarget,
    claim_email,
    owed_images,
    owed_wakes,
    owed_wakes_elsewhere,
    record_movable,
    record_notified,
    record_stopped,
    record_target,
    record_woken_everywhere,
    restart_deadlines,
    seen_targets,
    update_record,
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
from switch_core.visibility.box_rollback import retry_no_room, rollback_sweep
from switch_core.visibility.critical_wake import release_held_wakes
from switch_core.visibility.dependencies import process_keyed_id_key
from switch_core.visibility.keyed_id import KeyedIdKind

if TYPE_CHECKING:
    from switch_core.config import HostedBoxUpdate
    from switch_core.visibility.keyed_id import KeyedIdKey

logger = logging.getLogger(__name__)

Severity = Literal["critical", "high", "low"]

#: How long a box may stay awake on an older image, by its update's urgency,
#: counted from when the update was published, or for `low` and `high`
#: from when the operator first named the box movable if that is later
#: (`for_box`).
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
#: A notice older than this no longer counts (the box slept through its stop,
#: say, or the hold that followed it went unseen): a fresh one goes out, and
#: the full notice runs again, before any deadline stop.
NOTICE_STALE = timedelta(hours=1, minutes=15) + timedelta(hours=1)
#: What the operator says holds its rollout: no box is stopped for it then.
ROLLOUT_HELD = frozenset({"paused", "stopped_box_not_ready"})
#: An operator that has named its movable boxes before but reports without
#: them (it fell back for a Core that refused them, its saved progress is
#: held, or it was rolled back to a build from before the list) has nothing
#: stopped for it for this long; past it, it's taken for an operator from
#: before, which has every box behind stopped.
MOVABLE_GRACE = timedelta(hours=2)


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

    def for_box(self, movable_at: datetime | None) -> UpdateTarget:
        """The target as one box's deadline counts it: for `low` and `high`,
        from when its turn came (`movable_at`, the operator first naming it
        movable) if that is after publication, so a rollout that held a box
        back a while (an operator from before waiting on its canaries, say)
        doesn't put it past its deadline at once, with no notice. `critical`
        counts from publication."""
        if (
            movable_at is None
            or self.severity == "critical"
            or movable_at <= self.published_at
        ):
            return self
        return replace(self, published_at=movable_at)


Due = Literal["none", "notify", "stop"]


def notice_lead(target: UpdateTarget) -> timedelta:
    """How long before its stop a box's notice time comes: `STOP_NOTICE` for
    an update with time to spare (`high`, `low`, whose owners are emailed
    then); none for `critical`, which emails nobody and gives a running turn
    `CUT_IN` from its notice time."""
    return STOP_NOTICE if target.tells_owners() else timedelta(0)


def stop_deadline(
    target: UpdateTarget, notified_at: datetime | None
) -> datetime | None:
    """When a box's deadline stop may come: never before its notice time
    (None while it has none), and for `high` and `low` never sooner than
    `STOP_NOTICE` after it, so a deadline that passed while the rollout was
    held, or a late notice, still gives the full hour."""
    if notified_at is None:
        return None
    return max(target.deadline(), notified_at + notice_lead(target))


def due(target: UpdateTarget, now: datetime, notified_at: datetime | None) -> Due:
    """What a box still awake on an older image is due now, quiet or not: its
    owner told `notice_lead` before the deadline, or at once if that has
    passed and they weren't; then a stop from `stop_deadline` (`may_stop`
    decides whether now)."""
    if notified_at is None:
        return "notify" if now >= target.deadline() - notice_lead(target) else "none"
    stop = stop_deadline(target, notified_at)
    return "stop" if stop is not None and now >= stop else "none"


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


def may_stop(
    target: UpdateTarget,
    turns: TurnActivity,
    now: datetime,
    notified_at: datetime | None,
) -> bool:
    """Whether a box past its stop deadline (`stop_deadline`) may be put to
    sleep now: once no turn is running, or regardless `CUT_IN` past it. A
    running turn is never cut within the notice hour."""
    stop = stop_deadline(target, notified_at)
    if stop is None or now < stop:
        return False
    return not turns.running or now >= stop + CUT_IN


async def stop_for_update(
    session: AsyncSession,
    machine_id: str,
    allowed: Callable[[CloudMachine], Awaitable[bool]],
    now: datetime,
) -> bool:
    """Put an awake box to sleep (`idle`) for its update when `allowed` says
    so, read again under the machine's lock: the next message wakes it as
    usual. `allowed` decides on fresh reads made while the lock is held
    (the box's turns, its update record, the operator's hold and movable
    boxes), never on what the pass read before. Never replaces a stop that holds the box (a pause, a suspension,
    an administrator's, a turn-off, a move): `stop` leaves those. True when
    the box was set to stop. The caller commits."""
    store = CloudMachineStore()
    machine = await store.locked(session, machine_id)
    if (
        machine is None
        or machine.backend != "box"
        or machine.state == "deleted"
        or machine.desired_state != "running"
        or not await allowed(machine)
    ):
        return False
    store.stop(machine, "idle", now)
    return machine.desired_state == "stopped"


def wake_may_change(
    machine: CloudMachine | None, target: UpdateTarget, images: set[str]
) -> bool:
    """Whether `wake_after_update` could do anything for a box owed a wake for
    `images`, as the pass read its row: wake it, now it runs the target or one
    it was stopped for, or record its wakes no longer owed (gone, awake, or
    held by another stop). A box still asleep for its update on an older
    image, it leaves as it is."""
    if machine is None or machine.state == "deleted" or not idle_sleeping(machine):
        return True
    running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
    return isinstance(running, str) and (
        target.runs(running) or any(running.startswith(digest_of(i)) for i in images)
    )


async def wake_after_update(
    session: AsyncSession, machine_id: str, target: UpdateTarget, now: datetime
) -> bool:
    """Wake a box put to sleep for an update once it reports the target
    image, or an image it was stopped for (a target a newer one replaced:
    it got what it was stopped for). Decided under its lock on fresh reads:
    the machine, and the wakes still owed it, so a wake another process
    settled meanwhile isn't made again. Its wakes are no longer owed once
    it's woken, awake already (a message woke it), held by another stop, or
    gone. True when it was woken. The caller commits."""
    store = CloudMachineStore()
    machine = await store.locked(session, machine_id)
    if machine is None or machine.state == "deleted" or not idle_sleeping(machine):
        await record_woken_everywhere(session, machine_id, now)
        return False
    owed = await owed_images(session, machine_id)
    if not owed:
        return False
    running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
    if not isinstance(running, str) or not (
        target.runs(running) or any(running.startswith(digest_of(i)) for i in owed)
    ):
        return False
    try:
        store.start(machine, now)
    except CloudMachineConflict:
        return False
    await record_woken_everywhere(session, machine_id, now)
    record_machine_event(session, "woken", "update", machine.backend)
    return True


# ── How boxes on the target are doing, for the operator ──────────────────────


def runs_healthy(machine: CloudMachine, short: str, now: datetime) -> bool:
    """Whether a box runs the image whose short digest is `short` (12 hex
    characters) and is healthy on it: ready and seen running, every
    controller on it reporting (`FRESH_HEARTBEAT`) and reported for this start
    (since it was seen running, or at its current revision, as the ready
    check counts it), and no container restart since then. Ready containers alone
    can be a crash loop between restarts; this is the box doing its work."""
    facts = (machine.heartbeat or {}).get(BOX_KEY) or {}
    image = facts.get("image")
    if (
        machine.state != "ready"
        or machine.desired_state != "running"
        or not isinstance(image, str)
        or not image.startswith(f"sha256:{short}")
    ):
        return False
    reports = controller_reports(machine).values()
    since = machine.running_observed_at
    if not reports or since is None:
        return False
    try:
        for report in reports:
            at = datetime.fromisoformat(report["at"])
            # As the ready check counts a report (`workspace_reported`): since
            # the box was seen running, or at its current revision, as a
            # controller nearly always reports before the scaler sees it.
            this_start = at >= since or report.get("revision") == machine.revision
            if now - at > FRESH_HEARTBEAT or not this_start:
                return False
        restarts = facts.get("restart_times") or []
        for value in restarts if isinstance(restarts, list) else []:
            if datetime.fromisoformat(value) >= since:
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def never_ran_before(machine: CloudMachine) -> bool:
    """Whether a box has never come up ready on a start before its current
    one: a failed wake of one like that (a broken setup, no room) says
    nothing about a new image."""
    if machine.first_ready_at is None:
        return True
    since = machine.running_observed_at
    return since is not None and machine.first_ready_at >= since


@dataclass(frozen=True)
class BoxHealth:
    """Of the box namespaces asked about: those healthy on the image, and
    those Core knows (a box machine of its own) that aren't. A namespace in
    neither is one Core can't say for. `ran_before`: those whose last run
    before the move went well (Core put them to sleep for this update while
    quiet, its controllers reporting); `never_ran`: those that never came up
    before this start (`never_ran_before`). One in neither is unknown."""

    healthy: list[str]
    not_healthy: list[str]
    ran_before: list[str]
    never_ran: list[str]
    # Each known box's owner, by their keyed id (never a name or an email):
    # the operator counts at most one failed wake per owner.
    owners: dict[str, str]


async def box_namespaces(
    session: AsyncSession, key: KeyedIdKey, namespaces: frozenset[str]
) -> dict[str, CloudMachine]:
    """The live box machines whose current namespace is among `namespaces`
    (one read of the fleet; none at all for no namespaces)."""
    if not namespaces:
        return {}
    rows = await session.scalars(
        select(CloudMachine).where(
            CloudMachine.backend == "box", CloudMachine.state != "deleted"
        )
    )
    found: dict[str, CloudMachine] = {}
    for machine in rows:
        namespace = box_namespace_for(
            box_keyed_id_at(key, machine.id, machine.box_generation or 0)
        )
        if namespace in namespaces:
            found[namespace] = machine
    return found


async def box_health(
    session: AsyncSession,
    key: KeyedIdKey,
    short: str,
    machines: dict[str, CloudMachine],
    now: datetime,
) -> BoxHealth:
    """How the boxes the operator asked about (`machines`, by namespace, as
    `box_namespaces` found them) are doing on its target (`runs_healthy`)."""
    healthy = sorted(
        ns for ns, machine in machines.items() if runs_healthy(machine, short, now)
    )
    stopped_for_it: set[str] = set()
    if machines:
        rows = await session.execute(
            select(BoxUpdateRow.machine_id, BoxUpdateRow.image).where(
                BoxUpdateRow.machine_id.in_([m.id for m in machines.values()]),
                BoxUpdateRow.stopped_at.is_not(None),
            )
        )
        stopped_for_it = {
            machine_id
            for machine_id, image in rows.all()
            if digest_of(image).startswith(f"sha256:{short}")
        }
    return BoxHealth(
        healthy,
        sorted(set(machines) - set(healthy)),
        sorted(ns for ns, machine in machines.items() if machine.id in stopped_for_it),
        sorted(ns for ns, machine in machines.items() if never_ran_before(machine)),
        {
            ns: key.keyed_id(KeyedIdKind.USER, machine.owner_id)
            for ns, machine in machines.items()
        },
    )


# ── The sweep ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PendingBox:
    """An awake box still on an older image than the target."""

    machine_id: str
    owner_id: str
    tenant_id: str
    # The operator named it among the boxes it would move now (False from an
    # operator that doesn't say): its deadline counts from its turn.
    named_movable: bool = False
    # The image digest it runs, as the scaler reported it: which earlier
    # updates it hasn't received (`pending_updates`).
    running: str | None = None


@dataclass(frozen=True)
class Pending:
    """The current target, None without one; the awake boxes behind it; and
    whether the operator holds its rollout, when no box is stopped by default."""

    target: UpdateTarget | None
    boxes: list[PendingBox]
    held: bool
    # The operator is only quiet (`OPERATOR_FRESH`), not holding: stops wait,
    # but each box's turn and notice stand.
    silent: bool = False
    # What each box behind serves, as read to find them, by machine id, so the
    # pass reads their turns without reading that again.
    served: Mapping[str, list[WorkspaceOnMachine]] = field(default_factory=dict)


class PendingUpdates(Protocol):
    """Where the sweep learns the current target and which awake boxes are
    behind it."""

    async def read(self, now: datetime) -> Pending: ...

    async def still_pending(
        self, machine: CloudMachine, target: UpdateTarget, now: datetime
    ) -> bool:
        """Read again, just before a stop: whether `machine` (read under its
        lock) is still behind `target`, the operator neither holding nor
        silent, and still among the boxes it would move now."""
        ...


def digest_of(image: str) -> str:
    """The `sha256:…` digest of a pinned image (`name@sha256:…`), as the
    scaler reports a box's (`heartbeat["box"]["image"]`)."""
    return image.rsplit("@", 1)[-1]


def _same_image(a: UpdateTarget | None, b: UpdateTarget) -> bool:
    """Whether `a` names `b`'s image, either by its full digest or by the
    operator's short one."""
    if a is None:
        return False
    first, second = digest_of(a.image), digest_of(b.image)
    return first.startswith(second) or second.startswith(first)


@dataclass(frozen=True)
class OperatorTarget:
    """What the box operator last reported of its rollout: its target, by its
    short digest (None when it hasn't reported one lately), whether it holds
    the rollout, and the box namespaces it would move now if they were
    asleep (None from an operator that doesn't say). `silent`: an operator
    that has named its movable boxes before has stopped reporting, or reports
    without them, so Core can't tell which boxes it would move; nothing is
    stopped then, and `target` is its last one, for the wakes still owed."""

    target: UpdateTarget | None
    held: bool = False
    movable: frozenset[str] | None = None
    silent: bool = False


async def operator_target(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> OperatorTarget:
    """The box operator's last rollout report (`OperatorTarget`)."""
    with no_tenant():
        async with session_factory() as session:
            report = await operator(session)
            await session.commit()
    if report is None:
        return OperatorTarget(None)
    rollout = report.rollout or {}
    short = rollout.get("image")
    since = report.rollout_target_since or report.seen_at
    target = (
        UpdateTarget(f"sha256:{short}", "low", since)
        if isinstance(short, str)
        else None
    )
    named = report.rollout_movable_seen_at
    if now - report.seen_at > OPERATOR_FRESH:
        # Quiet: one that named its movable boxes before is held for (it moves
        # nothing while away); one that never did, as before.
        return OperatorTarget(target if named else None, silent=named is not None)
    movable = rollout.get("movable")
    if named is not None and (target is None or not isinstance(movable, list)):
        if now - named <= MOVABLE_GRACE:
            return OperatorTarget(target, silent=True)
    if target is None:
        return OperatorTarget(None)
    held = bool(ROLLOUT_HELD & set(rollout.get("blocked") or []))
    return OperatorTarget(
        target,
        held,
        frozenset(ns for ns in movable if isinstance(ns, str))
        if isinstance(movable, list)
        else None,
    )


async def rollout_generation(
    session_factory: async_sessionmaker[AsyncSession], target: UpdateTarget
) -> int:
    """The operator's hold-and-resume count for `target`, as it last
    reported it (0 when it hasn't, or for another image)."""
    with no_tenant():
        async with session_factory() as session:
            report = await operator(session)
            await session.commit()
    return generation_of(report, target)


def generation_of(report: HostedOperatorReport | None, target: UpdateTarget) -> int:
    """`rollout_generation` from a report already read."""
    if (
        report is None
        or report.rollout_generation is None
        or report.rollout_generation_image is None
        or not digest_of(target.image).startswith(
            f"sha256:{report.rollout_generation_image}"
        )
    ):
        return 0
    return report.rollout_generation


async def _seen(
    session_factory: async_sessionmaker[AsyncSession],
    target: UpdateTarget,
    now: datetime,
) -> list[SeenTarget]:
    """The targets Core has seen, oldest first, `target` kept among them the
    first time it's seen (with its urgency when the configuration names it)."""
    with no_tenant():
        async with session_factory() as session:
            await record_target(
                session,
                image=target.image,
                severity=target.severity,
                published_at=target.published_at,
                source="config" if "@" in target.image else "seen",
                now=now,
            )
            seen = await seen_targets(session)
            await session.commit()
    return seen


def _with_seen_urgency(target: UpdateTarget, seen: list[SeenTarget]) -> UpdateTarget:
    """The operator's own target (by short digest, not named by the
    configuration) at the urgency the operator gave it, as kept."""
    if "@" in target.image:
        return target
    ours = digest_of(target.image)
    entry = next((t for t in seen if ours.startswith(t.digest)), None)
    if entry is None or entry.severity == target.severity:
        return target
    return replace(target, severity=entry.severity)  # type: ignore[arg-type]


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
    # Whether the last read found the operator silent, so the change is
    # logged once rather than every pass.
    _was_silent: list[bool] = field(default_factory=lambda: [False], compare=False)

    def _target(self, reported: OperatorTarget) -> UpdateTarget | None:
        # The configured update is for its own image: once the operator's
        # target has moved on to another, it no longer applies.
        if self.target is not None and (
            reported.target is None
            or digest_of(self.target.image).startswith(digest_of(reported.target.image))
        ):
            return self.target
        return reported.target

    async def still_pending(
        self, machine: CloudMachine, target: UpdateTarget, now: datetime
    ) -> bool:
        reported = await operator_target(self.session_factory, now)
        current = self._target(reported)
        # The same image, whatever urgency the sweep raised it to: the
        # operator's own target always reads as `low` here, and the sweep
        # takes its urgency from the kept history (`_with_seen_urgency`).
        if reported.silent or reported.held or not _same_image(current, target):
            return False
        running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
        if not isinstance(running, str) or target.runs(running):
            return False
        if machine.rolled_back_target is not None and digest_of(
            target.image
        ).startswith(f"sha256:{machine.rolled_back_target}"):
            # Moved back from this target (`box_rollback`): left on its old
            # image until the target changes.
            return False
        if reported.movable is None or self.key is None:
            return True
        namespace = box_namespace_for(
            box_keyed_id_at(self.key, machine.id, machine.box_generation or 0)
        )
        return namespace in reported.movable

    async def read(self, now: datetime) -> Pending:
        reported = await operator_target(self.session_factory, now)
        held = reported.held
        movable = reported.movable if self.key is not None else None
        target = self._target(reported)
        if reported.silent != self._was_silent[0]:
            self._was_silent[0] = reported.silent
            if reported.silent:
                logger.warning(
                    "The box operator isn't saying which boxes it would move"
                    " (quiet, or reporting without them): no box is stopped for"
                    " an update until it does."
                )
            else:
                logger.info("The box operator names its movable boxes again.")
        if reported.silent:
            # Nothing stopped: no box is known to be movable. Wakes still owed
            # for the target still go.
            return Pending(target, [], True, silent=True)
        if target is None:
            return Pending(None, [], False)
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
        candidates: list[tuple[str, str, str]] = []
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
            candidates.append((machine_id, owner_id, running))
        # What every box behind serves, in one read.
        served = await workspaces_on_many(
            self.session_factory, [machine_id for machine_id, _, _ in candidates]
        )
        behind = [
            PendingBox(
                machine_id,
                owner_id,
                served[machine_id][0].tenant_id,
                movable is not None and self.key is not None,
                running,
            )
            for machine_id, owner_id, running in candidates
            if served[machine_id]
        ]
        return Pending(target, behind, held, served=served)


#: The turns on each box (`turn_activities`, the session factory bound), from
#: what each serves, by machine id, as of now: one read for every box in a pass.
TurnsOf = Callable[
    [Mapping[str, list[WorkspaceOnMachine]], datetime],
    Awaitable[Mapping[str, TurnActivity]],
]

#: The owner notice (`box_update_notice.notify_box_update`, the session factory
#: and mailer bound): called after the sweep has committed, holding nothing.
NotifyOwner = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class StopLimits:
    """The most boxes one sweep (every `HOSTED_SWEEP_EVERY_SECONDS`) puts to
    sleep for an update: at a quiet spell (`quiet`), and at a deadline. A
    gate opening or a critical update would otherwise stop every quiet box
    at once, and wake them all together, each node pulling the new image at
    the same moment. Deadline stops have a budget of their own, so quiet
    ones never starve them; a box over either limit waits for the next
    sweep."""

    quiet: int = 20
    deadline: int = 50
    # Stops of boxes behind on a critical update, any reason: none means no
    # limit (the default), as a critical update puts speed first; a number
    # is a safety valve. The trade-off: every node may pull the new image at
    # once.
    critical: int | None = None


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


def stop_at(
    target: UpdateTarget, action: Due, now: datetime, notified_at: datetime | None
) -> datetime:
    """The stop a box was put to sleep for, as its audit event says: its
    stop deadline, or now for a quiet box not yet due."""
    stop = stop_deadline(target, notified_at)
    return stop if action == "stop" and stop is not None else now


#: The urgencies, least to most urgent.
RANK: dict[str, int] = {"low": 0, "high": 1, "critical": 2}


def pending_updates(
    seen: list[SeenTarget], target: UpdateTarget, running: str | None
) -> list[UpdateTarget]:
    """The updates before `target` that a box running `running` hasn't
    received: those Core saw after the one it runs, or every one before the
    target if it runs none Core kept (or isn't known)."""
    ours = digest_of(target.image)
    at = next((i for i, t in enumerate(seen) if ours.startswith(t.digest)), None)
    if at is None:
        return []
    before = seen[:at]
    on = None
    if isinstance(running, str):
        on = next(
            (
                i
                for i in range(len(before) - 1, -1, -1)
                if running.startswith(before[i].digest)
            ),
            None,
        )
    behind = before if on is None else before[on + 1 :]
    return [UpdateTarget(t.image, t.severity, t.published_at) for t in behind]  # type: ignore[arg-type]


def stacked(
    target: UpdateTarget, older: list[UpdateTarget], movable_at: datetime | None
) -> UpdateTarget:
    """The target as one box takes it: the highest urgency among the target
    and the `older` updates the box hasn't received, its deadline counted
    as for that urgency (from the box's turn, `for_box`), and never later
    than any of those older updates' own deadlines."""
    severity = max(
        [target.severity, *(u.severity for u in older)], key=RANK.__getitem__
    )
    mine = replace(target, severity=severity).for_box(movable_at)
    if older:
        soonest = min(u.deadline() for u in older)
        if soonest < mine.deadline():
            mine = replace(mine, published_at=soonest - DEADLINES[mine.severity])
    return mine


async def box_target(
    session_factory: async_sessionmaker[AsyncSession],
    box: PendingBox,
    target: UpdateTarget,
    older: list[UpdateTarget],
    record: BoxUpdateRecord | None,
    generation: int,
    now: datetime,
) -> UpdateTarget:
    """The target as `box`'s deadline counts it (`stacked`): the highest
    urgency among the updates it hasn't received, and for `low` and `high`
    its turn recorded the first time the operator names it movable in this
    `generation` of the rollout, then read back from its record."""
    raised = stacked(target, older, None)
    if not box.named_movable or raised.severity == "critical":
        return raised
    if record is not None and record.movable_at is not None:
        return stacked(target, older, record.movable_at)
    with no_tenant():
        async with session_factory() as session:
            movable_at = await record_movable(
                session,
                box.machine_id,
                target.image,
                raised.severity,
                now,
                generation=generation,
            )
            await session.commit()
    return stacked(target, older, movable_at)


async def _notify_if_due(
    session_factory: async_sessionmaker[AsyncSession],
    box: PendingBox,
    target: UpdateTarget,
    record: BoxUpdateRecord | None,
    generation: int,
    notify: NotifyOwner,
    now: datetime,
    result: SweepResult,
) -> Due:
    """Tell the owner of the stop an update's deadline brings, once, when
    due and the update tells owners: recorded first, so the notice goes at
    most once per box and image. At the deadline, one never told is told
    first. `target` is as the box's deadline counts it (`box_target`), and
    `record` what was done about its update so far."""
    told = None if record is None else record.notified_at
    action = due(target, now, told)
    if action != "notify":
        return action
    # The stop the notice is for: the deadline, or an hour from now if that's
    # later; for critical, within `CUT_IN` (when a running reply is cut).
    deadline = (
        max(target.deadline(), now + STOP_NOTICE)
        if target.tells_owners()
        else now + CUT_IN
    )
    with no_tenant():
        async with session_factory() as session:
            # The notice time, which the stop counts from, recorded once per
            # box, image and generation: another process that got here first
            # has recorded it, so this one doesn't.
            first = await record_notified(
                session,
                box.machine_id,
                target.image,
                target.severity,
                deadline,
                now,
                generation=generation,
                stale_before=now - NOTICE_STALE,
            )
            # The email, only for an update that tells owners (`high`, `low`),
            # and once per box and image, as ever: a notice time set again
            # (after a hold, or a stale one) sends nothing more.
            email = (
                first
                and target.tells_owners()
                and await claim_email(session, box.machine_id, target.image, now)
            )
            if email:
                await _record(
                    session,
                    ServerAuditAction.HOSTED_BOX_UPDATE_NOTIFIED,
                    box,
                    target,
                    deadline,
                )
            await session.commit()
    if email:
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
    limits: StopLimits = StopLimits(),
) -> SweepResult:
    """One pass over the boxes behind the current update: each put to sleep
    when its update allows (the module's rules) and `limits` has room, its
    owner told first where a deadline brings the stop, then every box put
    to sleep for the update woken once it runs the new image. A notice that
    fails is logged, never retried, and never holds the stop. Each box in
    transactions of its own, so one failing leaves the rest."""
    result = SweepResult()
    # Wakes held for a critical update's move first go before anything else.
    result.woken.extend(await release_held_wakes(session_factory, now))
    # The automatic rollback's marks and alerts, and Core's own retries of
    # starts the cluster had no room for (`box_rollback`).
    key = process_keyed_id_key()
    await rollback_sweep(session_factory, key, now)
    await retry_no_room(session_factory, key, now)
    found = await pending.read(now)
    target = found.target
    if target is None:
        return result
    left: dict[str, float] = {
        "quiet": limits.quiet,
        "deadline": limits.deadline,
        "critical": float("inf") if limits.critical is None else limits.critical,
    }
    if found.held and not found.silent:
        # Nothing is stopped while the operator holds its rollout: it wouldn't
        # move them. Nor does the hold use up anyone's time: each box's turn
        # and notice start again once it goes on.
        with no_tenant():
            async with session_factory() as session:
                await restart_deadlines(session, target.image)
                await session.commit()
    generation = await rollout_generation(session_factory, target)
    seen = await _seen(session_factory, target, now)
    target = _with_seen_urgency(target, seen)
    boxes = [] if found.held else found.boxes
    # What every box's first look rests on, read once for all of them: its
    # update record and machine row in one statement each, and its turns in
    # one a workspace, from what each serves as `pending` read it. These only
    # skip a box; a stop is still decided under its lock (`decide`).
    ids = [box.machine_id for box in boxes]
    records: dict[str, BoxUpdateRecord] = {}
    machines: dict[str, CloudMachine] = {}
    activity: Mapping[str, TurnActivity] = {}
    if boxes:
        with no_tenant():
            async with session_factory() as session:
                records = await update_records(
                    session,
                    ids,
                    target.image,
                    generation=generation,
                    stale_before=now - NOTICE_STALE,
                )
                machines = {
                    machine.id: machine
                    for machine in await session.scalars(
                        select(CloudMachine).where(any_of(CloudMachine.id, ids))
                    )
                }
                await session.commit()
        activity = await turns_of({i: found.served.get(i, []) for i in ids}, now)
    for box in boxes:
        try:
            record = records.get(box.machine_id)
            mine = await box_target(
                session_factory,
                box,
                target,
                pending_updates(seen, target, box.running),
                record,
                generation,
                now,
            )
            action = await _notify_if_due(
                session_factory, box, mine, record, generation, notify, now, result
            )
            # What was read so far only skips a box: the stop itself is
            # decided on fresh reads under the box's lock (`decide`).
            past = action == "stop"
            if mine.severity == "critical":
                over = not left["critical"]
            else:
                over = (not past and not left["quiet"]) or (
                    past and not (left["quiet"] or left["deadline"])
                )
            if over:
                result.waiting.append(box.machine_id)  # over this sweep's limit
                continue
            # As the pass read it: a box that wouldn't be stopped isn't locked.
            # Not when a notice was recorded just now, which the record read
            # before it doesn't show (critical's stop counts from it).
            seen_machine = machines.get(box.machine_id)
            early = activity.get(box.machine_id)
            if seen_machine is not None and early is not None and action != "notify":
                told = None if record is None else record.notified_at
                if not (
                    may_stop(mine, early, now, told) or quiet(seen_machine, early, now)
                ):
                    result.waiting.append(box.machine_id)
                    continue
            decided: dict[str, Any] = {}

            async def decide(machine: CloudMachine, box: PendingBox = box) -> bool:
                if (
                    machine.woken_old_at is not None
                    and now - machine.woken_old_at < CUT_IN
                ):
                    # Woken on its old image when a held wake ran out: its
                    # message gets its reply before the box is stopped again.
                    return False
                if not await pending.still_pending(machine, target, now):
                    return False
                # One fresh read, nothing written: the generation, the box's
                # update record and the updates seen.
                with no_tenant():
                    async with session_factory() as fresh:
                        fresh_generation = generation_of(await operator(fresh), target)
                        record = await update_record(
                            fresh,
                            box.machine_id,
                            target.image,
                            generation=fresh_generation,
                            stale_before=now - NOTICE_STALE,
                        )
                        fresh_seen = await seen_targets(fresh)
                        await fresh.commit()
                running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
                target_now = _with_seen_urgency(target, fresh_seen)
                mine = await box_target(
                    session_factory,
                    box,
                    target_now,
                    pending_updates(fresh_seen, target_now, running),
                    record,
                    fresh_generation,
                    now,
                )
                told = None if record is None else record.notified_at
                # Read again for the stop itself, on the row held under the lock,
                # so a turn that started since the pass's first read is never cut.
                served = {box.machine_id: await workspaces_of(session_factory, machine)}
                turns = (await turns_of(served, now))[box.machine_id]
                at_deadline = may_stop(mine, turns, now, told)
                budget = (
                    "critical"
                    if mine.severity == "critical"
                    else "deadline"
                    if at_deadline
                    else "quiet"
                )
                decided.update(mine=mine, budget=budget, told=told)
                return bool(left[budget]) and (
                    at_deadline or quiet(machine, turns, now)
                )

            with no_tenant():
                async with session_factory() as session:
                    if await stop_for_update(session, box.machine_id, decide, now):
                        await record_stopped(
                            session, box.machine_id, target.image, target.severity, now
                        )
                        await _record(
                            session,
                            ServerAuditAction.HOSTED_BOX_UPDATE_STOPPED,
                            box,
                            target,
                            stop_at(decided["mine"], action, now, decided["told"]),
                        )
                        record_machine_event(session, "stopped", "update", "box")
                        result.stopped.append(box.machine_id)
                        left[decided["budget"]] -= 1
                    else:
                        result.waiting.append(box.machine_id)
                    await session.commit()
        except Exception as exc:
            logger.error(
                "Box update sweep failed for machine %s (%s)",
                box.machine_id,
                type(exc).__name__,
            )
    if not (left["quiet"] and left["deadline"] and left["critical"]):
        logger.info(
            "Box update sweep reached its stop limit (%d quiet, %d at a deadline);"
            " the rest wait for the next sweep.",
            limits.quiet,
            limits.deadline,
        )
    # Boxes stopped for this target, then those stopped for one it replaced:
    # each woken once it runs this target or the one it was stopped for, so a
    # box stopped for an update isn't left asleep when another follows it.
    with no_tenant():
        async with session_factory() as session:
            owed = [(m, target.image) for m in await owed_wakes(session, target.image)]
            owed += await owed_wakes_elsewhere(session, target.image)
            await session.commit()
    owed_for: dict[str, set[str]] = {}
    for machine_id, image in owed:
        owed_for.setdefault(machine_id, set()).add(image)
    with no_tenant():
        async with session_factory() as session:
            asleep = {
                machine.id: machine
                for machine in await session.scalars(
                    select(CloudMachine).where(any_of(CloudMachine.id, list(owed_for)))
                )
            }
            await session.commit()
    tried: set[str] = set()
    for machine_id, _ in owed:
        if machine_id in tried:
            continue
        tried.add(machine_id)
        # Still asleep on its old image: nothing to do until the operator has
        # moved it, so it isn't locked to be asked.
        if not wake_may_change(asleep.get(machine_id), target, owed_for[machine_id]):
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
    limits: StopLimits = StopLimits(),
) -> Callable[[datetime], Awaitable[SweepResult]]:
    """The sweep as one step of the hosted sweep's pass (`after`): against the
    configured target, or the operator's, and the boxes the scaler reports
    behind it (only those the operator would move now, when it says, and
    `key` turns them into its namespaces)."""
    pending = StoredPendingUpdates(session_factory, target, key)

    async def turns_of(
        served: Mapping[str, list[WorkspaceOnMachine]], now: datetime
    ) -> Mapping[str, TurnActivity]:
        return await turn_activities(session_factory, served, now)

    async def run(now: datetime) -> SweepResult:
        return await sweep_box_updates(
            session_factory, pending, turns_of, notify, now, limits
        )

    return run

"""Switch Cloud machines, which run the agent controller.

A cloud machine is its owner's (`CloudMachine`). A box serves one workspace; a
v1 machine may serve several. For each workspace it boots a
`switch-agent-controller` of its own, and enrolls it with a one-time code Core
mints in that workspace and hands over when it prepares the machine. The
controller it enrolls as is linked to the workspace's row on the machine
(`MachineWorkspace.controller_id`); the owner's managed agents placed on it run
there, and its status reports are what make the machine ready. On a box every
agent runs as the same OS user on one shared disk, so the agents on a box share
one trust domain.

Enrollment codes and controllers belong to agent management, which Core does
not import (`management/wiring.py` installs it here with
`set_cloud_enrollment`); Core keeps the machine side.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.id_lists import any_of
from switch_core.db.models import (
    AgentController,
    AgentControllerEnrollmentCode,
    AgentDefinition,
    CloudMachine,
    MachineWorkspace,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.standing import stands_in
from switch_core.db.stores.box_update_request_store import hold_wake
from switch_core.db.stores.hosted_machine_store import (
    FROM_POOL_KEY,
    CloudMachineStore,
    WorkspaceOnMachine,
    await_reconnect,
    bump_revision,
    idle_sleeping,
    revoke_box_controllers,
    serves_workspace,
    tenants_known,
    workspace_on,
    workspaces_on,
    workspaces_on_many,
)
from switch_core.gateway.dependencies import current_telemetry
from switch_core.keys import Keyring
from switch_core.logging_context import STRUCTURED_FIELDS
from switch_core.observability.hosted import (
    box_summary,
    record_box_report,
    record_controller_restart,
    record_machine_event,
    record_provisioned,
    record_start_stage,
    reports_memory,
)
from switch_core.telemetry import emit_after_commit
from switch_core.telemetry.people import as_person
from switch_core.tenant_context import current_tenant_id, no_tenant
from switch_core.visibility.box_provision import (
    provision_times,
    record_controllers_revoked,
    revived_at,
)
from switch_core.visibility.box_rollback import hold_for_stuck
from switch_core.visibility.critical_wake import hold_for_critical

# How recent the machine's last status report must be for its silence to count
# as idle rather than as a machine that stopped reporting.
FRESH_HEARTBEAT = timedelta(minutes=5)

logger = logging.getLogger(__name__)


class CloudEnrollment(Protocol):
    """What agent management does for a cloud machine's controller."""

    async def machine_enrollment_code(
        self, session: AsyncSession, workspace: MachineWorkspace, now: datetime
    ) -> str:
        """A new one-time code the machine's controller for the bound workspace
        enrolls with. The caller commits."""
        ...

    async def machine_enrollment_code_live(
        self, session: AsyncSession, code: str, now: datetime
    ) -> bool:
        """Whether `code` can still enroll: unused and unexpired."""
        ...

    async def retire_machine_enrollment_code(
        self, session: AsyncSession, code: str
    ) -> None:
        """Make an unused `code` stop working. A code something already
        enrolled with is left alone: its controller depends on nothing it
        holds, and that row is the record of what it enrolled. The caller
        commits."""
        ...

    async def revoke_machine_controller(
        self, session: AsyncSession, tenant_id: str, controller_id: str
    ) -> None:
        """Revoke a cleaned-up machine's old controller as its row is revived:
        its credential, open operations and sealed logins go, so nothing of
        the old box works again. Already revoked is fine. The caller commits."""
        ...

    def announce_revoked(self, controller_ids: list[str]) -> None:
        """Tell every process these controllers are revoked, so each drops
        their streams at once. After the revoking transaction commits."""
        ...


_enrollment: CloudEnrollment | None = None


def set_cloud_enrollment(enrollment: CloudEnrollment | None) -> None:
    global _enrollment
    _enrollment = enrollment


class CloudEnrollmentUnavailable(Exception):
    """Controller machines need agent management, and this server does not run it."""


def cloud_enrollment() -> CloudEnrollment:
    if _enrollment is None:
        raise CloudEnrollmentUnavailable(
            "Cloud machines need agent management, which has not started on this server."
        )
    return _enrollment


async def live_controller(
    session: AsyncSession, workspace: MachineWorkspace
) -> AgentController | None:
    """The controller the machine enrolled as in the workspace, unless it was
    revoked since."""
    if workspace.controller_id is None:
        return None
    controller = await session.get(
        AgentController, workspace.controller_id, populate_existing=True
    )
    if (
        controller is None
        or controller.tenant_id != require_tenant_id()
        or controller.revoked_at is not None
    ):
        return None
    return controller


async def enrollment_code(
    session: AsyncSession,
    workspace: MachineWorkspace,
    revision: int,
    keyring: Keyring,
    now: datetime,
    *,
    fresh: bool,
) -> str:
    """The code the machine's controller for the workspace enrolls with at the
    machine's `revision`: the same one for every retry of a revision while it
    can still enroll, and a new one for a new revision, or once the stored one
    has expired or been used (a box whose first start comes after its code's
    15 minutes gets a fresh one, never a dead one). A new code makes the
    old unused one stop working, so a box has one live code at a time. Callers
    hold the machine's lock (`CloudMachineStore.locked`), so two at once can't
    both mint. The caller commits.

    `fresh=False` is a v1 machine's: the stored code for the revision is reused
    as it is, and nothing is retired, as before boxes."""
    if not fresh:
        if (
            workspace.enrollment_code_revision == revision
            and workspace.enrollment_code_encrypted is not None
        ):
            return keyring.decrypt(workspace.enrollment_code_encrypted)
        code = await cloud_enrollment().machine_enrollment_code(session, workspace, now)
        workspace.enrollment_code_encrypted = keyring.encrypt(code)
        workspace.enrollment_code_revision = revision
        return code
    enrollment = cloud_enrollment()
    if (
        workspace.enrollment_code_revision == revision
        and workspace.enrollment_code_encrypted is not None
    ):
        stored = keyring.decrypt(workspace.enrollment_code_encrypted)
        if await enrollment.machine_enrollment_code_live(session, stored, now):
            return stored
        await enrollment.retire_machine_enrollment_code(session, stored)
    elif workspace.enrollment_code_encrypted is not None:
        # A new revision: the previous revision's code, if unused, stops working.
        await enrollment.retire_machine_enrollment_code(
            session, keyring.decrypt(workspace.enrollment_code_encrypted)
        )
    code = await enrollment.machine_enrollment_code(session, workspace, now)
    workspace.enrollment_code_encrypted = keyring.encrypt(code)
    workspace.enrollment_code_revision = revision
    return code


async def retire_workspace_code(
    session: AsyncSession, workspace: MachineWorkspace, keyring: Keyring
) -> None:
    """Stop the workspace's stored enrolment code working, if unused, and
    forget it, so the next `prepare` mints a fresh one. For a pause or a
    turn-off: a code from before can't enrol after a resume.
    The caller commits."""
    if workspace.enrollment_code_encrypted is None:
        return
    try:
        enrollment = cloud_enrollment()
    except CloudEnrollmentUnavailable:
        return
    await enrollment.retire_machine_enrollment_code(
        session, keyring.decrypt(workspace.enrollment_code_encrypted)
    )
    workspace.enrollment_code_encrypted = None
    workspace.enrollment_code_revision = None


async def machine_of_controller(
    session: AsyncSession, controller_id: str
) -> tuple[CloudMachine, MachineWorkspace] | None:
    """The live machine running `controller_id` for the bound workspace,
    locked, with the workspace's row on it; None for any other controller."""
    workspace = await session.scalar(
        select(MachineWorkspace).where(
            MachineWorkspace.tenant_id == require_tenant_id(),
            MachineWorkspace.controller_id == controller_id,
        )
    )
    if workspace is None:
        return None
    machine = await CloudMachineStore().locked(session, workspace.machine_id)
    if (
        machine is None
        or machine.state == "deleted"
        or not serves_workspace(machine, workspace.tenant_id)
    ):
        return None
    return machine, workspace


async def enroll_revoked_again(
    session: AsyncSession, controller_id: str, now: datetime
) -> CloudMachine | None:
    """After the bound workspace's controller on a cloud machine is revoked,
    give the machine a new revision, so it is prepared again with a new code
    for that workspace and, running, relaunched on the same disk to enroll.
    The other workspaces keep their enrollment. A machine that is not meant to
    run enrolls at its next start. None for a controller on no cloud machine.
    The caller commits."""
    found = await machine_of_controller(session, controller_id)
    if found is None:
        return None
    machine, _workspace = found
    if machine.desired_state == "running":
        bump_revision(machine, now)
        await_reconnect(machine)
    return machine


def controller_reports(machine: CloudMachine) -> dict[str, dict[str, Any]]:
    """Per workspace on the machine (its `MachineWorkspace` id), what its
    controller last reported: `{at, sessions_running}`."""
    return dict((machine.heartbeat or {}).get("controllers") or {})


def workspace_reported(
    machine: CloudMachine,
    workspace_id: str,
    controller: AgentController | None = None,
) -> bool:
    """Whether the workspace's controller has reported since the machine was
    last seen starting: its agents can run.

    A box's controller nearly always reports before the scaler sees the
    box running, and the ready check makes the box ready on that report
    (`ready_if_both_signals`). So for a box, a report made at the
    machine's current revision counts too, under the ready check's own conditions: by
    `controller`, the workspace's own controller (read with that workspace
    bound), still live and unrevoked, and only for this workspace."""
    report = controller_reports(machine).get(workspace_id)
    if report is None or machine.running_observed_at is None:
        return False
    if datetime.fromisoformat(report["at"]) > machine.running_observed_at:
        return True
    return (
        machine.backend == "box"
        and report.get("revision") == machine.revision
        and controller is not None
        and report.get("controller_id") == controller.id
        and controller.revoked_at is None
        and controller.api_key_id is not None
    )


def _reading(free: Any, total: Any) -> dict[str, int] | None:
    if isinstance(free, int) and isinstance(total, int) and total > 0:
        return {"total_bytes": total, "available_bytes": free}
    return None


DISK_SCOPES = frozenset({"workspace", "unknown"})


def _disk_reading(machine_reading: dict[str, Any]) -> dict[str, Any] | None:
    """The disk figures, with the controller's `scope`: "workspace"
    when they are the agents' own volume, "unknown" otherwise. Unmarked (an
    older controller) they may be its own small volume. The apps show a disk
    only for "workspace"."""
    reading: dict[str, Any] | None = _reading(
        machine_reading.get("disk_free_bytes"),
        machine_reading.get("disk_total_bytes"),
    )
    scope = machine_reading.get("disk_scope")
    if reading is not None and scope is not None:
        # Anything outside the fixed set is "unknown", as the status schema reads it.
        reading["scope"] = (
            scope if isinstance(scope, str) and scope in DISK_SCOPES else "unknown"
        )
    return reading


def _log_new_login_problems(
    machine_id: str, before: Any, summary: dict[str, Any]
) -> None:
    """One line with a fixed event name when a provider's login problem
    first shows in a machine's reports, not on every report: the provider and
    reason (fixed words) and the machine id only."""
    previous = (
        before.get("metrics", {}).get("login_problems", {})
        if isinstance(before, dict) and isinstance(before.get("metrics"), dict)
        else {}
    )
    for key in sorted(summary.get("login_problems", {})):
        if key in previous:
            continue
        provider, _, reason = key.partition(":")
        logger.warning(
            "Cloud machine %s: the %s login is %s",
            machine_id,
            provider,
            reason,
            extra={
                STRUCTURED_FIELDS: {
                    "switch": {
                        "event": "hosted.provider_login_problem",
                        "provider": provider,
                        "reason": reason,
                        "machine": machine_id,
                    }
                }
            },
        )


async def _providers_in_use(session: AsyncSession, controller_id: str) -> set[str]:
    """The providers the managed agents placed on the controller run, stopped
    ones included: a login no agent there needs is no problem."""
    rows = await session.scalars(
        select(AgentDefinition.definition["provider"].astext).where(
            AgentDefinition.controller_id == controller_id
        )
    )
    return {provider for provider in rows if provider}


def _restarted(before: Any, started: str | None) -> bool:
    """Whether this workspace's controller names a new start time: the same
    seat reported one before, and this one differs. The first report with a
    start time, or a report without one, is not a restart."""
    previous = before.get("started_at") if isinstance(before, dict) else None
    return previous is not None and started is not None and started != previous


async def _provisioning_started(
    session: AsyncSession, machine: CloudMachine
) -> datetime:
    """When the machine now becoming ready for the first time was asked for:
    its row's creation, or for a box revived after a clean-up (same row, new
    box), its latest revival."""
    if machine.backend != "box":
        return machine.created_at
    revived = await revived_at(session, machine.id)
    return (
        revived
        if revived is not None and revived > machine.created_at
        else machine.created_at
    )


async def record_controller_status(
    session: AsyncSession,
    controller_id: str,
    machine_reading: dict[str, Any],
    agents: list[Any] | None = None,
    providers: list[Any] | None = None,
    started_at: datetime | None = None,
) -> None:
    """A status report from a cloud machine's controller is its heartbeat: it
    records the machine's disk and memory, and makes a machine that started
    at this revision ready. The caller commits.

    It also keeps the report's metrics summary beside it: counts and fixed
    words only (`observability.hosted.box_summary`), which the hosted metrics
    sampler reads. Never the report's ids or text. Login problems count only
    for providers an agent placed on the controller runs."""
    found = await machine_of_controller(session, controller_id)
    if found is None:
        return
    machine, workspace = found
    now = datetime.now(UTC)
    sessions = machine_reading.get("sessions_running")
    reports = controller_reports(machine)
    before = reports.get(workspace.id)
    in_use = await _providers_in_use(session, controller_id)
    summary = box_summary(
        machine_reading,
        agents or [],
        [
            entry
            for entry in providers or []
            if isinstance(entry, dict) and entry.get("provider") in in_use
        ],
        machine.backend,
    )
    _log_new_login_problems(machine.id, before, summary)
    started = None
    if started_at is not None:
        aware = started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)
        started = aware.astimezone(UTC).isoformat()
    if _restarted(before, started):
        record_controller_restart()
    reports[workspace.id] = {
        "at": now.isoformat(),
        "sessions_running": sessions if isinstance(sessions, int) else None,
        "metrics": summary,
        # Kept so the next report can tell a restart; a controller older
        # than the field sends none, and then nothing is counted.
        "started_at": started,
        # Which controller reported, at which revision (boxes only), for
        # `workspace_reported`.
        **(
            {"revision": machine.revision, "controller_id": controller_id}
            if machine.backend == "box"
            else {}
        ),
    }
    if reports_memory(reports, workspace.id, now):
        record_box_report(machine_reading, machine.backend)
    machine.heartbeat = {
        # Keys this function doesn't own (the operator's `box` facts) stay.
        **(machine.heartbeat or {}),
        "disk": _disk_reading(machine_reading),
        "memory": _reading(
            machine_reading.get("mem_free_bytes"),
            machine_reading.get("mem_total_bytes"),
        ),
        "controllers": reports,
    }
    machine.heartbeat_at = now
    if isinstance(sessions, int) and sessions > 0:
        machine.active_at = now
    if machine.backend == "box":
        # This controller has reported at this revision: the scaler's
        # `running`, if it comes second, makes the box ready on its own.
        machine.heartbeat[REPORTED_KEY] = {
            "revision": machine.revision,
            "controller_id": controller_id,
            "tenant_id": workspace.tenant_id,
            # Its first report at this revision, for the start's stages.
            "at": _first_report_at(machine.heartbeat, machine.revision, now),
        }
        # A box whose start was given up on but that reports in anyway.
        recover_late_start(machine, now)
    await ready_if_both_signals(session, machine, now, reported_now=True)


# Where the heartbeat keeps the last controller report seen at the machine's
# revision (boxes only): its revision, controller and
# workspace, and when the first report at that revision came.
REPORTED_KEY = "reported"
# A v2 box start's clock, for its current revision: when the person's first
# request that needs the box came (`note_start_click`), and its case.
START_KEY = "start"
# When the person's first request for this machine came, ever (cleared when
# the row is revived): a box already ready then is a first start of 0 s.
FIRST_CLICK_KEY = "first_click"
# When a box's controller first enrolled at the machine's revision, for the
# start's `controller_enrolled` stage.
ENROLLED_KEY = "enrolled"
# The revision whose cluster steps (`start_steps`) were counted, so a resent
# observation doesn't count them twice.
STEPS_KEY = "start_steps_revision"
# When Core first gave a box its enrolment code at the machine's revision, for
# the start's `code_issued` stage: what follows, to `box_running`, is the box's
# pod seeing the code (the kubelet's Secret refresh) and its starter finishing.
CODE_KEY = "code_issued"


def note_code_issued(machine: CloudMachine, now: datetime) -> None:
    """Core just handed a box an enrolment code: the first at this revision is
    kept, for the start's stages. The caller holds the machine's lock and
    commits. Nothing for a v1 machine."""
    if machine.backend != "box":
        return
    previous = (machine.heartbeat or {}).get(CODE_KEY)
    if isinstance(previous, dict) and previous.get("revision") == machine.revision:
        return
    machine.heartbeat = {
        **(machine.heartbeat or {}),
        CODE_KEY: {"revision": machine.revision, "at": now.isoformat()},
    }


def _pool_word(machine: CloudMachine, first_start: bool) -> str:
    """`yes` or `no` for a first start whose claim recorded whether it took a
    warm pool box, else `none`."""
    from_pool = (machine.heartbeat or {}).get(FROM_POOL_KEY)
    if not first_start or not isinstance(from_pool, bool):
        return "none"
    return "yes" if from_pool else "no"


def note_enrolled(machine: CloudMachine, now: datetime) -> None:
    """A box's controller just enrolled: its first enrolment at this
    revision, for the start's stages. The caller holds the machine's lock and
    commits. Nothing for a v1 machine."""
    if machine.backend != "box":
        return
    previous = (machine.heartbeat or {}).get(ENROLLED_KEY)
    if isinstance(previous, dict) and previous.get("revision") == machine.revision:
        return
    machine.heartbeat = {
        **(machine.heartbeat or {}),
        ENROLLED_KEY: {"revision": machine.revision, "at": now.isoformat()},
    }


def note_start_steps(machine: CloudMachine, revision: int) -> str | None:
    """Whether the box scaler's cluster steps for a box's start at `revision`
    are to be counted: the start's case the first time at that revision, and
    None after (or for a v1 machine or another revision). The caller holds
    the machine's lock, commits, and counts them once it has."""
    if machine.backend != "box" or revision != machine.revision:
        return None
    heartbeat = dict(machine.heartbeat or {})
    if heartbeat.get(STEPS_KEY) == revision:
        return None
    heartbeat[STEPS_KEY] = revision
    machine.heartbeat = heartbeat
    started = heartbeat.get(START_KEY)
    case = (
        str(started["case"])
        if isinstance(started, dict) and started.get("revision") == revision
        else ("first_start" if machine.first_ready_at is None else "wake")
    )
    return case


def _first_report_at(heartbeat: Any, revision: int, now: datetime) -> str:
    previous = (heartbeat or {}).get(REPORTED_KEY)
    if (
        isinstance(previous, dict)
        and previous.get("revision") == revision
        and isinstance(previous.get("at"), str)
    ):
        return str(previous["at"])
    return now.isoformat()


def note_start_click(machine: CloudMachine, now: datetime) -> None:
    """Start the clock for a box's start: the person's first request that
    needs the box (opening hosted agents, placing an agent, a message waking
    it, or the owner's Start), once per revision. A box already ready needs no
    start; if that's the person's very first request, it's a first start of
    0 s. The caller holds the machine's lock and commits. Nothing for a v1
    machine."""
    if machine.backend != "box":
        return
    heartbeat = dict(machine.heartbeat or {})
    first_click = FIRST_CLICK_KEY not in heartbeat
    heartbeat.setdefault(FIRST_CLICK_KEY, now.isoformat())
    started = heartbeat.get(START_KEY)
    if machine.state == "ready" and machine.desired_state == "running":
        if first_click:
            record_start_stage("first_start", "total", 0.0, _pool_word(machine, True))
    elif not (
        isinstance(started, dict) and started.get("revision") == machine.revision
    ):
        heartbeat[START_KEY] = {
            "revision": machine.revision,
            "case": "first_start" if machine.first_ready_at is None else "wake",
            "clicked_at": now.isoformat(),
        }
    machine.heartbeat = heartbeat


def note_start_message(machine: CloudMachine, agent_id: str, now: datetime) -> bool:
    """A message was addressed to `agent_id`, which runs on this box: the
    first one since its start's click is kept in the start's record, per
    agent, for `note_first_reply` to time the reply from. Nothing once the
    start has its first reply, or with no start at this revision. Whether it
    was kept. The caller holds the machine's lock and commits."""
    heartbeat = machine.heartbeat or {}
    started = heartbeat.get(START_KEY)
    if (
        machine.backend != "box"
        or not isinstance(started, dict)
        or started.get("revision") != machine.revision
        or "replied_at" in started
    ):
        return False
    messaged = started.get("messaged")
    messaged = messaged if isinstance(messaged, dict) else {}
    if agent_id in messaged:
        return False
    machine.heartbeat = {
        **heartbeat,
        START_KEY: {**started, "messaged": {**messaged, agent_id: now.isoformat()}},
    }
    return True


# The box scaler's word that a starting box is waiting for room in the cluster
# (its pod Pending and unschedulable), at this revision, kept until any other
# observation of the box replaces it.
ROOM_KEY = "waiting_for_room"


def note_waiting_for_room(machine: CloudMachine, waiting: bool, now: datetime) -> None:
    """Keep, or clear, the box scaler's `waiting_for_room` for a v2 box at its
    current revision. The caller holds the machine's lock and commits."""
    if machine.backend != "box":
        return
    heartbeat = dict(machine.heartbeat or {})
    marked = heartbeat.get(ROOM_KEY)
    if waiting:
        if isinstance(marked, dict) and marked.get("revision") == machine.revision:
            return
        heartbeat[ROOM_KEY] = {"revision": machine.revision, "since": now.isoformat()}
    elif ROOM_KEY in heartbeat:
        del heartbeat[ROOM_KEY]
    else:
        return
    machine.heartbeat = heartbeat


def waiting_for_room(machine: CloudMachine) -> bool:
    """The box scaler says the box is waiting for room in the cluster, at
    this revision."""
    marked = (machine.heartbeat or {}).get(ROOM_KEY)
    return isinstance(marked, dict) and marked.get("revision") == machine.revision


def box_starting(machine: CloudMachine) -> bool:
    """Whether a v2 box wanted running is still starting: its own state is
    `queued` or `provisioning`. The summary's `start` (`start_summary`) and
    the owner's Retry of a stalled start (`start_stalled`) both ask this, so
    Console offers Try again exactly where Retry takes it. A box that is up
    but reads `provisioning` in a workspace (its controller there hasn't
    reported, or an operator's move holds the agents on v1) is not starting:
    there is no start to start over."""
    return (
        machine.backend == "box"
        and machine.desired_state == "running"
        and machine.state in ("queued", "provisioning")
    )


def start_summary(machine: CloudMachine) -> dict | None:
    """What the owner's summary says about a v2 box still starting
    (`box_starting`), for the Console's "still starting" hint and its Try
    again, else None; Console then times the wait itself and offers no Try
    again. `kind` is `first` until the box has ever been ready, then `wake`;
    `since` is when the first request that needed this start came in, at the
    current revision (`note_start_click`'s marker), or None when there's no
    marker for it. Core doesn't say "slow": the Console works that out from `since`.
    `waiting_for_room` is true while the box scaler says the box is waiting
    for room in the cluster (its own, longer, limit), at this revision.
    `from_pool`, on a first start the claim recorded, says whether the box
    was a warm pool box or is being made from scratch."""
    if not box_starting(machine):
        return None
    marker = (machine.heartbeat or {}).get(START_KEY)
    since = (
        marker.get("clicked_at")
        if isinstance(marker, dict)
        and marker.get("revision") == machine.revision
        and _when(marker.get("clicked_at")) is not None
        else None
    )
    first = machine.first_ready_at is None
    from_pool = (machine.heartbeat or {}).get(FROM_POOL_KEY)
    return {
        "kind": "first" if first else "wake",
        "since": since,
        "waiting_for_room": waiting_for_room(machine),
        # A first start only, where the claim recorded it: a box taken from
        # the warm pool, or made from scratch (so slower). Absent for a wake.
        **({"from_pool": from_pool} if first and isinstance(from_pool, bool) else {}),
    }


# How long a box's start runs before its owner's Retry may start it over,
# rather than wait for the connect timeout: the Console's "taking longer than
# usual" point. A Retry starts the clock again, so one start is started over
# at most once in this long.
STALLED_START = timedelta(minutes=2)


def start_began(machine: CloudMachine) -> datetime:
    """When the box's current start began: its start clock at this revision
    (`note_start_click`), or its last change when there is none."""
    marker = (machine.heartbeat or {}).get(START_KEY)
    if isinstance(marker, dict) and marker.get("revision") == machine.revision:
        clicked = _when(marker.get("clicked_at"))
        if clicked is not None:
            return clicked
    return machine.updated_at


def start_stalled(machine: CloudMachine, now: datetime) -> bool:
    """Whether a box is still starting (`box_starting`) `STALLED_START` after
    its start began."""
    return box_starting(machine) and now - start_began(machine) >= STALLED_START


def start_segments(
    clock: datetime, marks: list[tuple[str, datetime | None]]
) -> list[tuple[str, float]]:
    """Each stage's own seconds, in order from `clock`: a stage that happened
    before the one before it (or before the clock) counts 0, and a stage with
    no time recorded is left out, its time counted in the next. So the stages
    always add up to the clock to the last stage."""
    out: list[tuple[str, float]] = []
    cursor = clock
    for stage, at in marks:
        if at is None:
            continue
        end = max(at, cursor)
        out.append((stage, (end - cursor).total_seconds()))
        cursor = end
    return out


async def _record_start_timings(
    session: AsyncSession, machine: CloudMachine, now: datetime, new_machine: bool
) -> None:
    """A v2 box just became ready: its start's stages, by case and stage only
    (`record_start_stage`). Timed from the start clock when the person's
    request came first; a first start is also timed from its box request
    (`since_box_request`), which may predate the click."""
    heartbeat = machine.heartbeat or {}
    started = heartbeat.get(START_KEY)
    if not (isinstance(started, dict) and started.get("revision") == machine.revision):
        started = None
    case = (
        str(started["case"])
        if started is not None
        else ("first_start" if new_machine else "wake")
    )
    pool = _pool_word(machine, case == "first_start")
    requested = claimed = provisioned = None
    if case == "first_start":
        requested, claimed, provisioned = await provision_times(
            session, machine.id, await revived_at(session, machine.id)
        )
        if requested is not None:
            record_start_stage(
                case, "since_box_request", (now - requested).total_seconds(), pool
            )
    if started is None:
        return  # the clock never started: nobody was waiting
    clock = _when(started.get("clicked_at"))
    if clock is None:
        return
    reported = heartbeat.get(REPORTED_KEY)
    reported_at = (
        _when(reported.get("at"))
        if isinstance(reported, dict) and reported.get("revision") == machine.revision
        else None
    )
    marks: list[tuple[str, datetime | None]] = []
    if case == "first_start":
        marks += [
            ("box_requested", requested),
            ("box_claimed", claimed),
            ("box_provisioned", provisioned),
        ]
    enrolled = heartbeat.get(ENROLLED_KEY)
    enrolled_at = (
        _when(enrolled.get("at"))
        if isinstance(enrolled, dict) and enrolled.get("revision") == machine.revision
        else None
    )
    code = heartbeat.get(CODE_KEY)
    code_at = (
        _when(code.get("at"))
        if isinstance(code, dict) and code.get("revision") == machine.revision
        else None
    )
    marks += [
        # The code comes before the box counts running: a box's pod is ready
        # only once its starter has seen the code, so `box_running` after
        # `code_issued` is the pod seeing it (the kubelet's Secret refresh).
        ("code_issued", code_at),
        ("box_running", machine.running_observed_at),
        ("controller_enrolled", enrolled_at),
        ("controller_reported", reported_at),
        ("ready", now),
    ]
    segments = start_segments(clock, marks)
    total = max((now - clock).total_seconds(), 0.0)
    for stage, seconds in segments:
        record_start_stage(case, stage, seconds, pool)
    record_start_stage(case, "total", total, pool)
    # Kept for the first reply (`note_first_reply`), at this revision.
    machine.heartbeat = {
        **heartbeat,
        START_KEY: {**started, "ready_at": now.isoformat(), "pool": pool},
    }
    _log_start("hosted.box_start", case, pool, {**dict(segments), "total": total})
    if _pending_replies is not None:
        _pending_replies.starts_ready()


def _log_start(event: str, case: str, pool: str, seconds: dict[str, float]) -> None:
    """One line with a fixed event name for a box start's timings: its case,
    whether it took a pool box, and each stage's seconds, rounded. No person,
    workspace or machine: a log-based metric is built from it where the
    metric export doesn't reach."""
    logger.info(
        "Box start timed: %s",
        event,
        extra={
            STRUCTURED_FIELDS: {
                "switch": {
                    "event": event,
                    "case": case,
                    "from_pool": pool,
                    **{
                        f"{stage}_seconds": round(value, 1)
                        for stage, value in seconds.items()
                    },
                }
            }
        },
    )


async def note_first_reply(
    session_factory: async_sessionmaker[AsyncSession], agent_id: str, now: datetime
) -> None:
    """An agent just posted: if it runs on a box whose start became ready at
    this revision and hasn't replied since, that's the start's first reply,
    timed from the person's request (`first_reply`), from ready
    (`reply_after_ready`) and, when a message was addressed to it since the
    click (`note_start_message`), from that message or from ready, whichever
    came later (`reply_after_message`), and kept so it's counted once. Called
    for every agent with a start pending (`PendingFirstReplies`). Ours to call
    only in the agent's own workspace."""
    tenant_id = current_tenant_id()
    if tenant_id is None:
        return
    async with tenant_session(session_factory, tenant_id) as session:
        found = await _ready_box_of(session, tenant_id, agent_id)
        if found is None or not _awaits_reply(found.heartbeat):
            return
        machine = await CloudMachineStore().locked(session, found.id)
        if machine is None:
            return
        started = (machine.heartbeat or {}).get(START_KEY)
        if not (
            isinstance(started, dict)
            and started.get("revision") == machine.revision
            and _awaits_reply(machine.heartbeat)
        ):
            return
        clock = _when(started.get("clicked_at"))
        ready = _when(started.get("ready_at"))
        messaged = started.get("messaged")
        asked = _when(messaged.get(agent_id)) if isinstance(messaged, dict) else None
        case, pool = str(started.get("case")), str(started.get("pool"))
        machine.heartbeat = {
            **(machine.heartbeat or {}),
            START_KEY: {**started, "replied_at": now.isoformat()},
        }
        await session.commit()
    seconds: dict[str, float] = {}
    if clock is not None:
        seconds["first_reply"] = max((now - clock).total_seconds(), 0.0)
    if ready is not None:
        seconds["reply_after_ready"] = max((now - ready).total_seconds(), 0.0)
        if asked is not None:
            seconds["reply_after_message"] = max(
                (now - max(asked, ready)).total_seconds(), 0.0
            )
    for stage, value in seconds.items():
        record_start_stage(case, stage, value, pool)
    _log_start("hosted.box_first_reply", case, pool, seconds)


async def _ready_box_of(
    session: AsyncSession, tenant_id: str, agent_id: str
) -> Row[tuple[str, Any]] | None:
    """The ready box running `agent_id` in the workspace, as its id and
    heartbeat, unlocked."""
    return (
        await session.execute(
            select(CloudMachine.id, CloudMachine.heartbeat)
            .join(MachineWorkspace, MachineWorkspace.machine_id == CloudMachine.id)
            .join(
                AgentDefinition,
                (AgentDefinition.tenant_id == MachineWorkspace.tenant_id)
                & (AgentDefinition.controller_id == MachineWorkspace.controller_id),
            )
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
                CloudMachine.backend == "box",
                CloudMachine.state == "ready",
            )
        )
    ).first()


async def note_first_message(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    agent_id: str,
    now: datetime,
) -> None:
    """A message was just addressed to an agent with a start pending: keep
    when, if it's the first (`note_start_message`)."""
    async with tenant_session(session_factory, tenant_id) as session:
        found = await _ready_box_of(session, tenant_id, agent_id)
        if found is None or not _awaits_reply(found.heartbeat):
            return
        machine = await CloudMachineStore().locked(session, found.id)
        if machine is not None and note_start_message(machine, agent_id, now):
            await session.commit()


class PendingFirstReplies:
    """Which agents have a box start waiting for its first reply, held in
    memory so an agent's message costs nothing unless it's one of them: the
    hook (`observe`) checks the set, and only reads the database for an agent
    in it. A message addressed to one of them (`addressed`) is checked the
    same way, and written once per agent here. The set is refreshed in the
    background, at most every `REFRESH_SECONDS`, from the boxes whose start is
    ready and unreplied within `WINDOW` (a reply later than that isn't a first
    reply worth timing), and soon after this process marks a start ready
    (`starts_ready`). A reply that comes before a refresh has seen its start
    isn't timed: a missed reading, never a wrong one."""

    REFRESH_SECONDS = 10.0
    WINDOW = timedelta(hours=1)

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._factory = session_factory
        self._clock = clock
        self.agents: frozenset[str] = frozenset()
        # By pending start (machine, revision): an agent's next start is new.
        self._starts: dict[str, tuple[str, Any]] = {}
        self._addressed: dict[str, tuple[str, Any]] = {}
        self._refreshed = float("-inf")
        self._refreshing: asyncio.Task[None] | None = None

    def starts_ready(self) -> None:
        """A start just became ready here: refresh at the next message."""
        self._refreshed = float("-inf")

    async def observe(self, agent_id: str, at: datetime) -> None:
        self._refresh_soon()
        if agent_id not in self.agents:
            return
        self.agents = self.agents - {agent_id}
        await note_first_reply(self._factory, agent_id, at)

    async def addressed(self, tenant_id: str, agent_id: str, at: datetime) -> None:
        self._refresh_soon()
        refreshing = self._refreshing
        if refreshing is not None and not refreshing.done():
            # The first message since a start became ready is what refreshes.
            await asyncio.shield(refreshing)
        start = self._starts.get(agent_id)
        if (
            agent_id not in self.agents
            or start is None
            or self._addressed.get(agent_id) == start
        ):
            return
        self._addressed[agent_id] = start
        await note_first_message(self._factory, tenant_id, agent_id, at)

    def _refresh_soon(self) -> None:
        if self._clock() - self._refreshed < self.REFRESH_SECONDS:
            return
        if self._refreshing is not None and not self._refreshing.done():
            return
        self._refreshed = self._clock()
        self._refreshing = asyncio.create_task(self._refresh_logged())

    async def _refresh_logged(self) -> None:
        try:
            await self.refresh(datetime.now(UTC))
        except Exception as exc:
            logger.warning(
                "Could not read the box starts awaiting a first reply (%s).",
                type(exc).__name__,
            )

    async def refresh(self, now: datetime) -> None:
        """The agents on boxes whose start is ready and unreplied, within
        `WINDOW`. One read of the ready boxes, then each pending box's
        workspaces for its agents."""
        with no_tenant():
            async with self._factory() as session:
                rows = (
                    await session.execute(
                        select(CloudMachine.id, CloudMachine.heartbeat).where(
                            CloudMachine.backend == "box",
                            CloudMachine.state == "ready",
                        )
                    )
                ).all()
        pending: list[tuple[str, Any]] = []
        for machine_id, heartbeat in rows:
            started = (
                (heartbeat or {}).get(START_KEY)
                if isinstance(heartbeat, dict)
                else None
            )
            ready = (
                _when(started.get("ready_at")) if isinstance(started, dict) else None
            )
            if (
                isinstance(started, dict)
                and _awaits_reply(heartbeat)
                and ready is not None
                and now - ready <= self.WINDOW
            ):
                pending.append((machine_id, started.get("revision")))
        starts: dict[str, tuple[str, Any]] = {}
        for machine_id, revision in pending:
            for workspace in await workspaces_on(self._factory, machine_id):
                if workspace.controller_id is None:
                    continue
                async with tenant_session(self._factory, workspace.tenant_id) as scoped:
                    for agent_id in await scoped.scalars(
                        select(AgentDefinition.agent_id).where(
                            AgentDefinition.tenant_id == workspace.tenant_id,
                            AgentDefinition.controller_id == workspace.controller_id,
                        )
                    ):
                        starts[agent_id] = (machine_id, revision)
        self.agents = frozenset(starts)
        self._starts = starts
        self._addressed = {
            agent_id: start
            for agent_id, start in self._addressed.items()
            if starts.get(agent_id) == start
        }


_pending_replies: PendingFirstReplies | None = None


def set_pending_replies(pending: PendingFirstReplies | None) -> None:
    global _pending_replies
    _pending_replies = pending


async def agent_addressed(tenant_id: str, agent_id: str, at: datetime) -> None:
    """A message was just addressed to an agent (`delivery/recipient.py`):
    kept for its box start's first reply, when one is pending. Never raises:
    it's timing only, and the message is delivered either way."""
    pending = _pending_replies
    if pending is None:
        return
    try:
        await pending.addressed(tenant_id, agent_id, at)
    except Exception as exc:
        logger.warning(
            "Could not keep when agent %s was first messaged for its box start (%s).",
            agent_id,
            type(exc).__name__,
        )


def _awaits_reply(heartbeat: Any) -> bool:
    started = (heartbeat or {}).get(START_KEY) if isinstance(heartbeat, dict) else None
    return (
        isinstance(started, dict)
        and "ready_at" in started
        and "replied_at" not in started
    )


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


# A v2 box start Core or the box scaler gave up on: in `error` with one of
# these codes, while still wanted running. Not `box_not_made` (Core already
# stopped it) and not `box_missing` (its own path).
GIVEN_UP = frozenset({"machine_needs_attention", "machine_connect_timeout", "no_room"})
# How long after giving up a box that comes up anyway is still taken as the
# person's start (`recover_late_start`); after that the sweep stops it.
LATE_GRACE = timedelta(minutes=15)


def given_up(machine: CloudMachine) -> bool:
    """Whether this is a v2 box start that was given up on but not stopped:
    its box may still come up, and nothing else would ever stop it."""
    return (
        machine.backend == "box"
        and machine.state == "error"
        and machine.desired_state == "running"
        and machine.error_code in GIVEN_UP
    )


def recover_late_start(machine: CloudMachine, now: datetime) -> bool:
    """A given-up box that comes up within `LATE_GRACE` (the scaler's
    `running`, or a report from its controller) is the person's start after
    all: back to `provisioning`, error cleared, so the usual both-signals rule
    makes it ready. Returns whether it did; the caller
    holds the machine's lock and commits."""
    if not given_up(machine):
        return False
    if now - machine.updated_at > LATE_GRACE:
        return False
    logger.info(
        "Cloud machine %s: its box came up after the start was given up (%s); "
        "taken as its start.",
        machine.id,
        machine.error_code,
    )
    machine.state = "provisioning"
    machine.error = None
    machine.error_code = None
    machine.updated_at = now
    return True


async def ready_if_both_signals(
    session: AsyncSession,
    machine: CloudMachine,
    now: datetime,
    *,
    reported_now: bool,
    factory: async_sessionmaker[AsyncSession] | None = None,
) -> bool:
    """Make a machine ready once both signals are in for it at its current
    revision: the scaler's `running` (`running_observed_at`, cleared by every
    revision bump) and a status report from its controller. The one place the
    decision is made, whichever signal comes second, so the two orders can't
    drift. Returns whether it became ready; the caller holds the machine's
    lock and commits.

    `reported_now` is the report path: an authenticated report from the
    machine's own controller is being recorded. Otherwise (the scaler's
    `running`; boxes only) the report must already be in:
    recorded at this revision, by the controller that is still that
    workspace's controller on this machine, and not revoked since (read with
    that workspace bound, through `factory`)."""
    if not (
        machine.state == "provisioning"
        and machine.desired_state == "running"
        and machine.running_observed_at is not None
    ):
        return False
    if not reported_now and not (
        machine.backend == "box"
        and factory is not None
        and await _reported_by_live_controller(factory, machine)
    ):
        return False
    machine.state = "ready"
    machine.error = None
    machine.error_code = None
    machine.updated_at = now
    # New until it has first been ready, however many revisions that took
    # (a retry after a failed start included). Only the first is timed,
    # since nothing records when a later start began.
    new_machine = machine.first_ready_at is None
    provisioning_seconds = None
    if new_machine:
        machine.first_ready_at = now
        # Clamped: the start is the database's clock, so a fast first
        # report can read a hair negative.
        asked_for = await _provisioning_started(session, machine)
        provisioning_seconds = max((now - asked_for).total_seconds(), 0.0)
    with as_person(machine.owner_id, on_behalf=True):
        emit_after_commit(
            session,
            current_telemetry(),
            "cloud_machine_ready",
            {
                "new_machine": new_machine,
                "provisioning_seconds": provisioning_seconds,
                "backend": machine.backend,
            },
        )
    record_machine_event(
        session, "ready", "new" if new_machine else "restart", machine.backend
    )
    if provisioning_seconds is not None:
        record_provisioned(provisioning_seconds, machine.backend)
    if machine.backend == "box":
        await _record_start_timings(session, machine, now, new_machine)
    return True


async def _reported_by_live_controller(
    factory: async_sessionmaker[AsyncSession], machine: CloudMachine
) -> bool:
    """Whether the report the heartbeat recorded is one at the machine's
    current revision, by the controller still serving that workspace on this
    machine, and unrevoked."""
    reported = (machine.heartbeat or {}).get(REPORTED_KEY)
    if not isinstance(reported, dict) or reported.get("revision") != machine.revision:
        return False
    controller_id = reported.get("controller_id")
    tenant_id = reported.get("tenant_id")
    if not isinstance(controller_id, str) or not isinstance(tenant_id, str):
        return False
    async with tenant_session(factory, tenant_id) as scoped:
        row = await workspace_on(scoped, machine.id)
        controller = (
            None
            if row is None or row.controller_id != controller_id
            else await scoped.scalar(
                select(AgentController).where(
                    AgentController.tenant_id == tenant_id,
                    AgentController.id == controller_id,
                )
            )
        )
        await scoped.commit()
    return (
        controller is not None
        and controller.revoked_at is None
        and controller.api_key_id is not None
    )


async def wake_controller_machine(
    session: AsyncSession,
    controller_id: str,
    now: datetime,
    trigger: Literal["message", "agent_placed", "returned", "provider_setup"],
    agent_id: str | None = None,
) -> CloudMachine | None:
    """The cloud machine running `controller_id`, started again if it was put
    to sleep when idle, and kept awake otherwise. A machine its owner stopped
    is left stopped. None for a controller that runs on no cloud machine. The
    caller holds no other machine lock, and commits; `trigger` is what woke
    it, for telemetry, and `agent_id` the agent a message was addressed to
    (`note_start_message`)."""
    found = await machine_of_controller(session, controller_id)
    if found is None:
        return None
    machine, workspace = found
    store = CloudMachineStore()
    if machine.backend != "box":
        # A v1 machine wakes as it always has: pause, turn-off and the rest
        # are powers over boxes.
        if idle_sleeping(machine):
            store.start(machine, now)
            with as_person(machine.owner_id, on_behalf=True):
                emit_after_commit(
                    session,
                    current_telemetry(),
                    "cloud_machine_woken",
                    {"trigger": trigger},
                )
            record_machine_event(session, "woken", trigger, machine.backend)
        elif machine.desired_state == "running":
            machine.active_at = now
        return machine
    # Paused, or turned off in this controller's workspace: a
    # message or a placement never wakes the box for it.
    from switch_core.visibility.hosted_access import block_reason_in

    if (
        await block_reason_in(session, machine.owner_id, workspace.tenant_id)
        is not None
    ):
        return machine
    if not await stands_in(session, workspace.tenant_id, machine.owner_id):
        # Its owner left the workspace: a message or a placement there never
        # wakes the box (leaving retires it).
        return machine
    if machine.desired_state in ("retained", "deleted"):
        # Retained or on its way out: only its owner's claim or Retry brings
        # it back, never a message or a placement, whatever stop reason it
        # was left with (a turn-off's included).
        return machine
    if idle_sleeping(machine) and await hold_wake(session, machine.id, now):
        # Its owner's update is moving it: woken once moved, never on the
        # image it's leaving (`box_update_now`).
        pass
    elif hold_for_stuck(machine, now):
        # Stuck on its update's target: woken once the operator has moved it
        # back (`box_rollback`), never started on the image it's stuck on.
        pass
    elif idle_sleeping(machine) and await hold_for_critical(session, machine, now):
        # Behind on a critical update: moved first, never started on the old
        # image; the hosted sweep wakes it (`critical_wake`).
        pass
    elif idle_sleeping(machine):
        store.start(machine, now)
        note_start_click(machine, now)
        with as_person(machine.owner_id, on_behalf=True):
            emit_after_commit(
                session,
                current_telemetry(),
                "cloud_machine_woken",
                {"trigger": trigger},
            )
        record_machine_event(session, "woken", trigger, machine.backend)
    elif machine.desired_state == "running":
        machine.active_at = now
    if agent_id is not None:
        note_start_message(machine, agent_id, now)
    return machine


async def wake_lifted_machine(
    session: AsyncSession,
    controller_id: str,
    now: datetime,
    agent_id: str | None = None,
) -> CloudMachine | None:
    """For a message to an agent whose controller is revoked: its hosted
    box, woken as `wake_controller_machine` wakes one, but only when that
    revoke was an operator's pause or an admin's turn-off (`revoked_by`).
    `wake_controller_machine` still refuses while the block holds, so this
    wakes a box only once it's lifted, and it then enrols a new controller
    with a fresh one-time code; the revoked one stays revoked. None for any
    other revoke (the owner's removal, a replaced or revived controller, or a
    path added later), or a controller on no cloud machine. The caller holds
    no other machine lock, and commits."""
    controller = await session.get(
        AgentController, controller_id, populate_existing=True
    )
    if (
        controller is None
        or controller.tenant_id != require_tenant_id()
        or controller.revoked_at is None
        or controller.revoked_by not in ("pause", "turn_off")
    ):
        return None
    return await wake_controller_machine(
        session, controller_id, now, "message", agent_id
    )


def controller_machine_idle(
    machine: CloudMachine, idle_after: timedelta, now: datetime
) -> bool:
    """Whether a controller machine has been idle for `idle_after`: the last
    status report of every controller it runs is recent and says no session
    runs, and neither a session nor a message addressed to its agents has kept
    it active since. Every report must be at least as new as that activity: a
    message after a report may have started a turn the report can't show,
    whatever `idle_after` is (an update's critical stop asks with none)."""
    reports = controller_reports(machine).values()
    return (
        bool(reports)
        and all(
            report.get("sessions_running") == 0
            and now - datetime.fromisoformat(report["at"]) <= FRESH_HEARTBEAT
            and datetime.fromisoformat(report["at"]) >= machine.active_at
            for report in reports
        )
        and now - machine.active_at >= idle_after
    )


async def clear_spent_codes(
    session_factory: async_sessionmaker[AsyncSession],
    machine_id: str,
    now: datetime,
) -> int:
    """Forget each of the machine's stored enrolment codes that can no longer
    enrol: expired, used, or retired (the encrypted copy lives only as long as
    the code). Each workspace on its own session
    with it bound, its row locked so a `prepare` minting at the same moment
    can't be undone. Returns how many were cleared; commits each."""
    cleared = 0
    # The machine's workspaces through the store's own lookup, then each one's
    # row read with that workspace bound (`tenant_session`).
    for served in await workspaces_on(session_factory, machine_id):
        tenant_id = served.tenant_id
        async with tenant_session(session_factory, tenant_id) as session:
            workspace = await session.scalar(
                select(MachineWorkspace)
                .where(
                    MachineWorkspace.tenant_id == tenant_id,
                    MachineWorkspace.machine_id == machine_id,
                    MachineWorkspace.enrollment_code_encrypted.is_not(None),
                )
                .with_for_update()
            )
            if workspace is None:
                continue
            live = await session.scalar(
                select(AgentControllerEnrollmentCode.id)
                .where(
                    AgentControllerEnrollmentCode.tenant_id == tenant_id,
                    AgentControllerEnrollmentCode.machine_workspace_id == workspace.id,
                    AgentControllerEnrollmentCode.api_key_id.is_not(None),
                    AgentControllerEnrollmentCode.used_at.is_(None),
                    AgentControllerEnrollmentCode.expires_at > now,
                )
                .limit(1)
            )
            if live is None:
                workspace.enrollment_code_encrypted = None
                workspace.enrollment_code_revision = None
                cleared += 1
            await session.commit()
    return cleared


async def clear_spent_codes_of(
    session_factory: async_sessionmaker[AsyncSession],
    machines: list[CloudMachine],
    now: datetime,
) -> int:
    """Forget each stored enrolment code of `machines` that can no longer
    enrol: expired, used, or retired (the encrypted copy lives only as long
    as the code). A box's workspace from its row (`tenants_known`), any other
    machine's as `workspaces_on_many` reads them. Each workspace on its own
    session with it bound, its rows locked first so a `prepare` minting at
    the same moment can't be undone, then its live codes read in one
    statement. Returns how many were cleared; commits each workspace."""
    machines_in: dict[str, list[str]] = {}
    unknown: list[str] = []
    for machine in machines:
        known = tenants_known(machine)
        if known is None:
            unknown.append(machine.id)
            continue
        for tenant_id in known:
            machines_in.setdefault(tenant_id, []).append(machine.id)
    for machine_id, workspaces in (
        await workspaces_on_many(session_factory, unknown)
    ).items():
        for workspace in workspaces:
            machines_in.setdefault(workspace.tenant_id, []).append(machine_id)
    cleared = 0
    for tenant_id, machine_ids in machines_in.items():
        async with tenant_session(session_factory, tenant_id) as session:
            rows = list(
                await session.scalars(
                    select(MachineWorkspace)
                    .where(
                        MachineWorkspace.tenant_id == tenant_id,
                        any_of(MachineWorkspace.machine_id, machine_ids),
                        MachineWorkspace.enrollment_code_encrypted.is_not(None),
                    )
                    .order_by(MachineWorkspace.id)
                    .with_for_update()
                )
            )
            if rows:
                live = set(
                    await session.scalars(
                        select(AgentControllerEnrollmentCode.machine_workspace_id)
                        .where(
                            AgentControllerEnrollmentCode.tenant_id == tenant_id,
                            any_of(
                                AgentControllerEnrollmentCode.machine_workspace_id,
                                [row.id for row in rows],
                            ),
                            AgentControllerEnrollmentCode.api_key_id.is_not(None),
                            AgentControllerEnrollmentCode.used_at.is_(None),
                            AgentControllerEnrollmentCode.expires_at > now,
                        )
                        .distinct()
                    )
                )
                for row in rows:
                    if row.id in live:
                        continue
                    row.enrollment_code_encrypted = None
                    row.enrollment_code_revision = None
                    cleared += 1
            await session.commit()
    return cleared


async def revoke_machine_controller(
    session: AsyncSession, tenant_id: str, controller_id: str
) -> None:
    """The revoke `CloudMachineStore.claim` takes to revive a machine.
    Raises `CloudEnrollmentUnavailable` without agent management, so a row
    whose old controller can't be revoked isn't revived."""
    await cloud_enrollment().revoke_machine_controller(
        session, tenant_id, controller_id
    )


async def forget_missing_box(
    factory: async_sessionmaker[AsyncSession],
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
    by: Literal["re_ask", "retry"],
) -> None:
    """A box the box scaler found missing takes its controller identity with
    it, as a revived box's does: each workspace controller is revoked and
    its stored code forgotten, so the new box gets a fresh code to enrol
    with. Without it `prepare` hands the new box no code (the old controller
    is still live), and it could never connect. For Core's one re-ask
    (`hosted_controller._box_missing`) and the owner's Retry.

    A `hosted.box_controllers_revoked` entry (the machine, the reason and how
    many controllers) is written and committed first, so no revoke is ever
    unrecorded; then each workspace commits its own revoke. The caller's own
    transaction commits after: if it fails, the revokes stand, which fails
    safe (the next report finds a revoked controller and the machine goes to
    error, for the owner's Retry)."""
    await record_controllers_revoked(
        factory,
        machine,
        by=by,
        controllers=sum(1 for w in workspaces if w.controller_id is not None),
    )
    try:
        enrollment: CloudEnrollment | None = cloud_enrollment()
    except CloudEnrollmentUnavailable:
        # Without agent management no controller could have enrolled.
        enrollment = None
    if enrollment is not None:
        revoked = await revoke_box_controllers(
            factory, machine, workspaces, enrollment.revoke_machine_controller
        )
        # Every process drops the old streams at once.
        enrollment.announce_revoked(revoked)
    for workspace in workspaces:
        async with tenant_session(factory, workspace.tenant_id) as scoped:
            row = await workspace_on(scoped, machine.id)
            if row is not None:
                row.enrollment_code_encrypted = None
                row.enrollment_code_revision = None
            await scoped.commit()

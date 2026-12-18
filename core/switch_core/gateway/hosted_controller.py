import logging
import secrets
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.suspension import owner_is_suspended, suspended_among
from switch_core.box_cluster import box_cluster_on, require_box_cluster
from switch_core.bridges.agent.refusals import (
    client_address,
    method_of,
    refusal_guard,
)
from switch_core.config import SwitchConfig
from switch_core.db.models import AgentController, CloudMachine
from switch_core.db.session_scope import tenant_session
from switch_core.db.standing import stands_in
from switch_core.db.stores import hosted_pool_store
from switch_core.db.stores.hosted_machine_store import (
    MACHINE_CONNECT_TIMEOUT,
    MACHINE_PAUSED,
    MACHINE_TURNED_OFF,
    CloudMachineStore,
    WorkspaceOnMachine,
    admin_stopped,
    box_deleted,
    bump_revision,
    ever_hosted,
    idle_sleeping,
    onboarding,
    retains,
    retention_expired,
    revoke_box_controllers,
    workspace_on,
    workspaces_of,
    workspaces_on,
    workspaces_on_many,
)
from switch_core.gateway.cloud_controllers import (
    LATE_GRACE,
    CloudEnrollmentUnavailable,
    clear_spent_codes_of,
    cloud_enrollment,
    controller_machine_idle,
    controller_reports,
    enrollment_code,
    forget_missing_box,
    given_up,
    live_controller,
    note_code_issued,
    note_start_click,
    note_start_steps,
    note_waiting_for_room,
    ready_if_both_signals,
    recover_late_start,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_config,
    get_session_factory,
)
from switch_core.gateway.hosted_machines import controller_settings
from switch_core.gateway.hosted_refusals import refusal
from switch_core.gateway.machine_cursor import (
    START,
    Cursor,
    base_query,
    changed_since,
    parse_cursor,
    snapshot_cursor,
)
from switch_core.logging_context import STRUCTURED_FIELDS
from switch_core.observability.hosted import (
    after_commit,
    reconciler_heard,
    record_cloud_error,
    record_controller_errors,
    record_credential_refusal,
    record_evictions,
    record_machine_event,
    record_start_steps,
)
from switch_core.providers.hosted import (
    HostedControllerSettings,
    open_to_all,
)
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.telemetry import emit_after_commit
from switch_core.telemetry.people import as_person
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.alerts import (
    CLUSTER_CONDITIONS,
    Condition,
    Verdict,
    apply_alert,
    apply_verdicts,
    cluster_verdicts,
    open_alerts,
)
from switch_core.visibility.box_facts import with_box_facts
from switch_core.visibility.box_identity import box_keyed_id
from switch_core.visibility.box_provision import (
    BOX_MISSING,
    BOX_NOT_MADE,
    ask_for_box,
    box_allowed,
    box_missing_error,
    boxes_expected,
    expire_binds,
    expire_provisions,
    missing_at_revision,
    open_provision_machines,
    owner_written,
    record_box_missing,
    removal_pending,
    sweep_pool,
)
from switch_core.visibility.box_removal import stuck_removals
from switch_core.visibility.cluster_report import (
    NODE_NAME,
    SHARED_SERVICES,
    ClusterReport,
    keep_cluster_report,
)
from switch_core.visibility.dependencies import process_keyed_id_key
from switch_core.visibility.hosted_access import block_reason_in
from switch_core.visibility.hosted_migration import leftovers_alerts
from switch_core.visibility.reason_codes import StopReason
from switch_core.visibility.recent_moves import recent_moves

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hosted-controller")

QUEUED_TIMEOUT = timedelta(minutes=10)
# A box in error that never hosted an agent is released this long after it
# failed, however long idle boxes are kept awake: nobody is waiting on it.
ERRORED_UNCLAIMED_AFTER = timedelta(minutes=30)


def _now() -> datetime:
    """The clock the box routes' overlap is checked against (tests replace it)."""
    return datetime.now(UTC)


def _bearer_is(supplied: str, value: str | None) -> bool:
    if value is None:
        return False
    return secrets.compare_digest(supplied.encode(), ("Bearer " + value).encode())


def which_controller_bearer(
    settings: HostedControllerSettings, supplied: str
) -> Literal["box", "controller"] | None:
    """Which controller bearer `supplied` is: the box workers' own
    (`box_controller_token`), v1's controller's (`token`), or neither. Both are
    compared on every call, so timing doesn't say which matched."""
    box_value = getattr(settings, "box_controller_token", None)
    box = _bearer_is(
        supplied, None if box_value is None else box_value.get_secret_value()
    )
    controller = _bearer_is(supplied, settings.token.get_secret_value())
    if box:
        return "box"
    if controller:
        return "controller"
    return None


def box_routes_take_controller_token(
    settings: HostedControllerSettings, now: datetime
) -> bool:
    """Whether the box-only routes still take v1's controller `token`: always
    while no `box_controller_token` is configured (a box cluster not moved over
    yet works as before), and until `box_routes_accept_controller_until`
    once one is. Past that, refused, whether or not it's still in the file."""
    if getattr(settings, "box_controller_token", None) is None:
        return True
    until = settings.box_routes_accept_controller_until
    if until is None:
        return False
    if now < until:
        return True
    box_overlap_log.lapsed(until)
    return False


class _BoxOverlapLog:
    """Per process: when the box routes' overlap was last logged as used, and
    which lapse has been warned about. Only times, never a bearer."""

    def __init__(self) -> None:
        self._used_at: datetime | None = None
        self._lapsed: set[datetime] = set()

    def used(self, now: datetime) -> None:
        if self._used_at is not None and now - self._used_at < timedelta(minutes=1):
            return
        self._used_at = now
        logger.info(
            "Box route call accepted on the controller's token "
            "(box_routes_accept_controller_until)"
        )

    def lapsed(self, until: datetime) -> None:
        if until in self._lapsed:
            return
        self._lapsed.add(until)
        logger.warning(
            "Box routes' move-over lapsed at %s and the controller's token is now "
            "refused there; remove box_routes_accept_controller_until from the "
            "hosted controller config",
            until.isoformat(),
        )

    def reset(self) -> None:
        self._used_at = None
        self._lapsed.clear()


box_overlap_log = _BoxOverlapLog()


async def controller_session(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """Authenticate a cloud controller, on a session with no tenant bound: v1's
    controller (`token`) or the box workers (`box_controller_token`), both of
    which list, prepare and report on machines.

    A cloud machine belongs to its owner rather than to a workspace, so this
    session reads machines and nothing scoped; what a machine runs in each
    workspace is read with that workspace bound (`workspaces_on`). The bearer
    credential is never accepted as a user or agent credential on other routes.
    """
    supplied = request.headers.get("authorization", "")
    if which_controller_bearer(settings, supplied) is None:
        _refuse(request, supplied)
    with no_tenant():
        async with factory() as session:
            yield session


ControllerScope = Literal["box", "vm"] | None


def controller_scope(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
) -> ControllerScope:
    """Which machines the calling controller may see and act on, on the shared
    routes: boxes for the box workers' bearer; v1 machines for v1's `token`
    once a box bearer is configured; every machine (None) for `token` while
    none is, so a box cluster not yet moved over works as before. Only ever
    used beside `controller_session`, which has already refused anything else."""
    which = which_controller_bearer(settings, request.headers.get("authorization", ""))
    if which == "box":
        return "box"
    if getattr(settings, "box_controller_token", None) is not None:
        return "vm"
    return None


async def box_controller_session(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """`controller_session` for the box-only routes (`/pool`, `/cluster`): the
    box workers' own bearer, and v1's controller `token` only while
    `box_routes_take_controller_token`. A refused `token` is logged as such
    (a worker still on the old bearer), in the server log only."""
    supplied = request.headers.get("authorization", "")
    now = _now()
    which = which_controller_bearer(settings, supplied)
    if which == "controller" and not box_routes_take_controller_token(settings, now):
        _refuse(request, supplied, reason="controller_token")
    if which is None:
        _refuse(request, supplied)
    if which == "controller" and getattr(settings, "box_controller_token", None):
        box_overlap_log.used(now)
    with no_tenant():
        async with factory() as session:
            yield session


def _refuse(
    request: Request,
    supplied: str,
    route: str = "hosted_controller",
    reason: str | None = None,
) -> NoReturn:
    """A refused cloud-controller credential: one WARN through the
    shared refusal guard, never the credential, then a 401. An address that
    keeps being refused gets a 429 at once instead. The correct token is
    checked first, by the caller, so it is served even from a locked address:
    the operator and the scaler can share one cluster address with anything
    else. Without a box cluster, as before boxes: counted, no lockout, no log
    line."""
    if not box_cluster_on():
        record_credential_refusal(
            reason or ("missing" if not supplied else "wrong"), route
        )
        raise HTTPException(401, "Invalid cloud controller credential.")
    guard = refusal_guard()
    address = client_address(request.scope)
    method = method_of(request.scope)
    if guard.locked(address):
        guard.refused(address, reason="locked_out", route=route, method=method)
        raise HTTPException(
            429,
            "Too many refused credentials from this address; try again later.",
            headers={"Retry-After": str(guard.retry_after_s(address))},
        )
    guard.refused(
        address,
        reason=reason or ("missing" if not supplied else "wrong"),
        route=route,
        method=method,
    )
    raise HTTPException(401, "Invalid cloud controller credential.")


def machine_item(machine: CloudMachine) -> dict:
    item = {
        "machine_id": machine.id,
        "state": machine.state,
        "desired_state": machine.desired_state,
        "revision": machine.revision,
        "data_volume_id": machine.data_volume_id,
        "retain_until": machine.retain_until.isoformat()
        if machine.retain_until
        else None,
        "expedite_deletion": machine.expedite_deletion,
        "bundle_revision": machine.revision,
    }
    # `vm` or `box`: the v1 controller acts only on `vm`, the box side only
    # on `box`. Without a box cluster, a v1 machine's row has no key, as
    # before boxes; a box's still says `box`, so the v1 controller leaves it.
    if box_cluster_on() or machine.backend == "box":
        item["backend"] = machine.backend
    if machine.backend == "box":
        # Whether the box may keep its proxy login: not while it's in error or
        # being deleted, except a start given up on that's still within the
        # grace period (a box waiting in its starter needs its login to come
        # up and be taken back). The egress lists drop the login on false.
        in_grace = (
            given_up(machine) and datetime.now(UTC) - machine.updated_at <= LATE_GRACE
        )
        item["egress"] = machine.desired_state != "deleted" and (
            machine.state != "error" or in_grace
        )
    return item


def _idle_stops(machine: CloudMachine, idle_minutes: int) -> bool:
    """Whether an idle machine is put to sleep: a message addressed to one of
    its agents wakes it again."""
    return idle_minutes > 0


def _connect_timed_out(machine: CloudMachine, now: datetime) -> bool:
    return (
        machine.state == "provisioning"
        and machine.running_observed_at is not None
        and now - machine.running_observed_at > MACHINE_CONNECT_TIMEOUT
        and (
            machine.heartbeat_at is None
            or machine.heartbeat_at <= machine.running_observed_at
        )
    )


def _start_timed_out(machine: CloudMachine, now: datetime) -> bool:
    return (
        machine.state == "provisioning"
        and machine.running_observed_at is None
        and now - machine.updated_at > MACHINE_CONNECT_TIMEOUT
    )


def _errored_unclaimed(machine: CloudMachine, now: datetime, idle_minutes: int) -> bool:
    """Whether a box in error is past `ERRORED_UNCLAIMED_AFTER`. Never with
    idle stops off (`idle_minutes` 0), when Switch releases nothing idle."""
    return (
        idle_minutes > 0
        and machine.state == "error"
        and machine.desired_state not in {"retained", "deleted"}
        and now - machine.updated_at > ERRORED_UNCLAIMED_AFTER
    )


def _retention_lapsed(machine: CloudMachine, now: datetime) -> bool:
    """Whether a retained machine is down and past its retention, so its disk
    goes. A v1 machine reports `retained`; a box never does: the box scaler
    reports any box it holds at 0 as `stopped` (`box_scaler.decide`), so a
    retained box is down once it is `stopped`. Either may be in `error`."""
    if not retention_expired(machine, now):
        return False
    if machine.state in {"retained", "error"}:
        return True
    return machine.backend == "box" and machine.state == "stopped"


def _needs_sweep(machine: CloudMachine, now: datetime, idle_minutes: int) -> bool:
    """Whether Switch has a lifecycle change to make to the machine. Never for
    one an administrator holds stopped: its disk stays until they release it."""
    return not admin_stopped(machine) and (
        (machine.state == "queued" and now - machine.updated_at > QUEUED_TIMEOUT)
        or _connect_timed_out(machine, now)
        or _start_timed_out(machine, now)
        or (given_up(machine) and now - machine.updated_at > LATE_GRACE)
        or _retention_lapsed(machine, now)
        or _errored_unclaimed(machine, now, idle_minutes)
        or idle_sleeping(machine)
        or (
            _idle_stops(machine, idle_minutes)
            and machine.state == "ready"
            and machine.desired_state == "running"
        )
    )


async def _revoke_box_controllers(
    factory: async_sessionmaker[AsyncSession],
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
) -> None:
    """A deleted box's controllers are revoked (`revoke_box_controllers`).
    Without agent management no controller could have enrolled."""
    try:
        enrollment = cloud_enrollment()
    except CloudEnrollmentUnavailable:
        return
    revoked = await revoke_box_controllers(
        factory, machine, workspaces, enrollment.revoke_machine_controller
    )
    # Every process drops the stream at once, as a purge's revoke does.
    enrollment.announce_revoked(revoked)


async def revoke_owned_box_controllers(
    factory: async_sessionmaker[AsyncSession], machine_ids: list[str]
) -> None:
    """After a commit that wanted deleted a box that's already its person's
    (a warm pool bind that failed after `owner_writing`), revoke its
    controllers, as the normal removal path does."""
    for machine_id in machine_ids:
        with no_tenant():
            async with factory() as session:
                machine = await session.get(CloudMachine, machine_id)
                await session.commit()
        if machine is not None:
            await _revoke_box_controllers(
                factory,
                machine,
                await workspaces_on(factory, machine_id, every_row=True),
            )


# The lifecycle change the sweep makes to a machine (`_sweep_step`).
SweepStep = Literal[
    "not_scheduled",
    "never_connected",
    "never_started",
    "gave_up",
    "retention_lapsed",
    "release",
    "idle",
]


def _sweep_step(
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
    idle_minutes: int,
    now: datetime,
    owner_suspended: bool,
    onboarding_grace: timedelta,
) -> SweepStep | None:
    """Which lifecycle change the sweep makes to the machine, None for none.
    A pure read of the machine and what it serves, so the sweep can ask it
    of every machine before locking only those it will change."""
    # Its person is still setting up (no agent yet, claimed within the grace):
    # never retained or removed, and an idle one sleeps instead.
    setting_up = onboarding(machine, workspaces, onboarding_grace, now)
    if admin_stopped(machine):
        return None
    if machine.state == "queued" and now - machine.updated_at > QUEUED_TIMEOUT:
        return "not_scheduled"
    if _connect_timed_out(machine, now):
        return "never_connected"
    if _start_timed_out(machine, now):
        return "never_started"
    if given_up(machine) and now - machine.updated_at > LATE_GRACE:
        return "gave_up"
    if _retention_lapsed(machine, now):
        return "retention_lapsed"
    if (
        _errored_unclaimed(machine, now, idle_minutes)
        and not ever_hosted(workspaces)
        and not setting_up
    ):
        return "release"
    if idle_sleeping(machine) and not setting_up:
        return "release"
    if (
        _idle_stops(machine, idle_minutes)
        and machine.state == "ready"
        and machine.desired_state == "running"
        and (
            controller_machine_idle(machine, timedelta(minutes=idle_minutes), now)
            # Its controllers are refused while their owner is suspended, so
            # they report nothing to find it idle by, and its agents are
            # stopped: it sleeps as an idle machine does, and a message
            # wakes it once the suspension is lifted.
            or owner_suspended
        )
    ):
        return "idle"
    return None


def _sweep_changes(
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
    idle_minutes: int,
    now: datetime,
    owner_suspended: bool,
    onboarding_grace: timedelta,
) -> bool:
    """Whether `_sweep` would change the machine: a release changes it only
    when it retains it (`retains`)."""
    step = _sweep_step(
        machine, workspaces, idle_minutes, now, owner_suspended, onboarding_grace
    )
    if step == "release":
        return retains(machine, workspaces)
    return step is not None


async def _sweep(
    session: AsyncSession,
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
    idle_minutes: int,
    retention_days: int,
    now: datetime,
    factory: async_sessionmaker[AsyncSession],
    owner_suspended: bool,
    onboarding_grace: timedelta = timedelta(0),
) -> None:
    store = CloudMachineStore()
    step = _sweep_step(
        machine, workspaces, idle_minutes, now, owner_suspended, onboarding_grace
    )
    if step == "not_scheduled":
        machine.state = "error"
        machine.error_code = "machine_connect_timeout"
        machine.error = "The cloud machine was not scheduled within 10 minutes. Retry it in Switch Console, or contact your administrator if it still cannot start."
        machine.updated_at = now
        _report_failure(session, machine, "not_scheduled")
    elif step == "never_connected":
        machine.state = "error"
        machine.error_code = "machine_connect_timeout"
        machine.error = "The cloud machine started but did not connect to Switch within 10 minutes. Retry it in Switch Console, or ask your administrator to check the machine's startup logs."
        machine.updated_at = now
        # A machine that has reported before ran once and didn't come back: a
        # failed wake or restart. One that never has is a first launch, even
        # retried (a retry moves the revision on too).
        _report_failure(
            session,
            machine,
            "never_connected",
            finer="wake_failed" if machine.heartbeat_at is not None else None,
        )
    elif step == "never_started":
        machine.state = "error"
        machine.error_code = "machine_connect_timeout"
        machine.error = "The cloud machine did not start within 10 minutes. Retry it in Switch Console, or contact your administrator if it still cannot start."
        machine.updated_at = now
        _report_failure(session, machine, "never_started")
    elif step == "gave_up":
        # A start given up on and not taken back within the grace period: the
        # box scaler takes the box to 0, so it never runs on, unwatched, with
        # its login. Still `error`, so the person sees why; Retry wants it
        # running again.
        machine.desired_state = "stopped"
        bump_revision(machine, now)
        record_machine_event(session, "stopped", "gave_up", machine.backend)
        logger.info(
            "Cloud machine %s: its box is stopped, its start given up (%s).",
            machine.id,
            machine.error_code,
        )
    elif step == "retention_lapsed":
        machine.desired_state = "deleted"
        bump_revision(machine, now)
        await _revoke_box_controllers(factory, machine, workspaces)
    elif step == "release":
        await store.release_if_empty(
            machine, workspaces, retention_days=retention_days, now=now
        )
    elif step == "idle":
        if not onboarding(
            machine, workspaces, onboarding_grace, now
        ) and await store.release_if_empty(
            machine, workspaces, retention_days=retention_days, now=now
        ):
            # Idle with no agents left: released with its disk kept rather
            # than stopped. Still the machine going quiet, so it's counted.
            record_machine_event(session, "stopped", "retained", machine.backend)
        else:
            store.stop(machine, "idle", now)
            with as_person(machine.owner_id, on_behalf=True):
                emit_after_commit(
                    session, current_telemetry(), "cloud_machine_idle_stopped", {}
                )
            record_machine_event(session, "stopped", "idle", machine.backend)


# The finer words the hosted metric and log line use beside product
# telemetry's reasons.
MachineFailure = Literal["wake_failed", "stop_failed", "launch_refused", "no_room"]

FailureReason = Literal[
    "not_scheduled",
    "never_started",
    "never_connected",
    "owner_left",
    "needs_attention",
    "reported",
]


def _observed_failure(error_code: str | None) -> FailureReason:
    """An error the machine reported: `needs_attention` for the one code an
    observation can carry, `reported` for any other."""
    return "needs_attention" if error_code == "machine_needs_attention" else "reported"


# Every desired state that means the machine should be going down.
STOPPING_STATES = frozenset({"stopped", "retained", "deleted"})


def _stop_failure(machine: CloudMachine) -> MachineFailure | None:
    """`stop_failed` for an error observed while the machine is wanted
    stopped, retained (stopped, disk kept) or deleted."""
    return "stop_failed" if machine.desired_state in STOPPING_STATES else None


def _observed_finer(
    machine: CloudMachine, reason: FailureReason, *, no_room: bool = False
) -> MachineFailure | None:
    """The hosted metric's finer word for an error a machine reported:
    `stop_failed` while it's wanted down; `launch_refused` for a machine that
    needs attention and has never been ready, so a launch that was refused or
    never came up (a bad image, a box that never got ready) counts as a launch
    failing; otherwise none."""
    if (stop := _stop_failure(machine)) is not None:
        return stop
    if no_room:
        return "no_room"
    if reason == "needs_attention" and machine.first_ready_at is None:
        return "launch_refused"
    return None


def _report_failure(
    session: AsyncSession,
    machine: CloudMachine,
    reason: FailureReason,
    *,
    finer: MachineFailure | None = None,
) -> None:
    """A machine has failed: product telemetry with `reason`, and the hosted
    metric and log line with `finer` where the operator can tell more
    (`wake_failed`, `stop_failed`) than product telemetry's fixed set says."""
    with as_person(machine.owner_id, on_behalf=True):
        emit_after_commit(
            session,
            current_telemetry(),
            "cloud_machine_failed",
            {"backend": machine.backend, "reason": reason},
        )
    word = finer or reason
    record_machine_event(session, "failed", word, machine.backend)
    # One line with a fixed event name, the reason and the machine id only
    # Under `switch.event`, not `event.name`, which some pipelines treat as
    # a product event.
    logger.warning(
        "Cloud machine %s failed: %s",
        machine.id,
        word,
        extra={
            STRUCTURED_FIELDS: {
                "switch": {
                    "event": "hosted.machine_failed",
                    "reason": word,
                    "machine": machine.id,
                }
            }
        },
    )


# When this process last cleared spent enrolment codes: the clear reads each
# workspace on its own session, so it runs at most once a minute, not on every
# poll. A code lives 15 minutes, so its copy outlives it by a minute at most.
_codes_cleared_at: datetime | None = None
CODES_CLEAR_EVERY = timedelta(minutes=1)


def _codes_due(now: datetime) -> bool:
    global _codes_cleared_at
    if _codes_cleared_at is not None and now - _codes_cleared_at < CODES_CLEAR_EVERY:
        return False
    _codes_cleared_at = now
    return True


async def _ask_for_waiting_boxes(
    factory: async_sessionmaker[AsyncSession],
    candidates: list[CloudMachine],
    being_made: frozenset[str],
    config: SwitchConfig,
    settings: HostedControllerSettings,
    now: datetime,
) -> None:
    """Ask again for boxes a cap held back, or a crash missed, between the
    claim and its request. Only for machines still starting, whose owner isn't
    paused and is still on the lists in a workspace they're turned on in; a
    machine that has ever run, or has a box, is skipped by the request itself."""
    for machine in candidates:
        if machine.id in being_made or machine.state not in {"provisioning", "queued"}:
            continue
        if machine.desired_state != "running" or machine.backend != "box":
            continue
        # The gates are checked by the request itself.
        await ask_for_box(
            factory, machine_id=machine.id, config=config, settings=settings, now=now
        )


def _needs_workspaces(machine: CloudMachine, now: datetime, idle_minutes: int) -> bool:
    """Whether what the machine serves can change what `_sweep_step` decides
    for it: only for a machine in error past `ERRORED_UNCLAIMED_AFTER` or one
    asleep after an idle stop, whose release turns on its agents and its
    person setting up. Any other's step is the same whatever it serves."""
    return _errored_unclaimed(machine, now, idle_minutes) or idle_sleeping(machine)


async def _sweep_lifecycles(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    candidates: list[CloudMachine],
    being_made: frozenset[str],
    config: SwitchConfig,
    now: datetime,
) -> None:
    """The lifecycle sweep of `candidates` (`_sweep`), but those whose box is
    still being made. Each is first decided as the pass read it, so only a
    machine the sweep will change is locked: from its row alone where what
    it serves can't matter (an awake box that isn't idle costs nothing),
    with what it serves read in one statement a workspace otherwise
    (`workspaces_on_many`), and which owners are suspended in one statement.
    Locked, the machine, what it serves and its owner's suspension are read
    again and `_sweep` decides on those: an agent placed, or a suspension
    lifted, since the pass's first read is never missed."""
    store = CloudMachineStore()
    idle_minutes = config.hosted_idle_stop_minutes
    grace = timedelta(hours=config.hosted_onboarding_grace_hours)
    due = [
        candidate
        for candidate in candidates
        if candidate.id not in being_made and _needs_sweep(candidate, now, idle_minutes)
    ]
    suspended = await suspended_among(
        session,
        {
            candidate.owner_id
            for candidate in due
            if _idle_stops(candidate, idle_minutes)
            and candidate.state == "ready"
            and candidate.desired_state == "running"
        },
    )
    await session.commit()
    served = await workspaces_on_many(
        factory,
        [
            candidate.id
            for candidate in due
            if _needs_workspaces(candidate, now, idle_minutes)
        ],
    )
    for candidate in due:
        if not _sweep_changes(
            candidate,
            served.get(candidate.id, []),
            idle_minutes,
            now,
            candidate.owner_id in suspended,
            grace,
        ):
            continue
        machine = await store.locked(session, candidate.id)
        if machine is not None:
            await _sweep(
                session,
                machine,
                await workspaces_of(factory, machine),
                idle_minutes,
                config.hosted_disk_retention_days,
                now,
                factory,
                await owner_is_suspended(session, machine.owner_id),
                grace,
            )
        await session.commit()


async def sweep_hosted_machines(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: HostedControllerSettings,
    now: datetime,
) -> list[CloudMachine]:
    """Switch's own lifecycle changes to cloud machines: the lifecycle sweep of
    every machine, v1's included, and with a box cluster the boxes' spent
    codes, expired box requests and boxes to ask for again. Run by Core's own
    loop (`hosted_sweep`), one process at a time, so it costs the same however
    many controllers poll and however often, and runs when none does. Returns
    the machines read at the start. The caller commits."""
    candidates = list(
        await session.scalars(
            select(CloudMachine)
            .where(CloudMachine.state != "deleted")
            .order_by(CloudMachine.created_at)
        )
    )
    boxes = box_cluster_on()
    being_made: frozenset[str] = frozenset()
    if boxes:
        # First, so a box whose request ran out is marked as not made before
        # the lifecycle sweep could time it out as never scheduled: the same
        # outcome whether Core's loop or the controller's poll gets there.
        await expire_provisions(session, now)
        await session.commit()
        # A warm pool bind gets `BIND_TIMEOUT` once taken; then its claim fails.
        owned: list[str] = []
        await expire_binds(session, now, owned)
        await session.commit()
        await revoke_owned_box_controllers(factory, owned)
        # A machine whose box is still being made is left alone: its start
        # clocks run from the box's existence, not the claim.
        being_made = await open_provision_machines(session, now)
    await _sweep_lifecycles(session, factory, candidates, being_made, config, now)
    if not boxes:
        return candidates
    if _codes_due(now):
        # Stored enrolment codes live no longer than the codes. A box's
        # only: a v1 machine's are kept, as before.
        await clear_spent_codes_of(
            factory,
            [candidate for candidate in candidates if candidate.backend == "box"],
            now,
        )
    await _ask_for_waiting_boxes(factory, candidates, being_made, config, settings, now)
    # The warm pool: retire what no claim should take, then refill.
    await sweep_pool(factory, config, now)
    # Boxes named for removal and still not gone: over an hour, or sooner
    # when an account deletion waits on one.
    await _stuck_removal_alerts(session, factory, now)
    # Deleted accounts' v1 copies the operator hasn't recorded destroyed.
    key = process_keyed_id_key()
    if key is not None:
        await leftovers_alerts(factory, key, now)
    return candidates


async def _stuck_removal_alerts(
    session: AsyncSession, factory: async_sessionmaker[AsyncSession], now: datetime
) -> None:
    """Raise A13 for each box whose removal is stuck (`stuck_removals`), and
    clear it for any no longer stuck. An alert that fails is logged and the
    sweep carries on."""
    key = process_keyed_id_key()
    if key is None:
        return
    stuck_ids = await stuck_removals(session, now)
    machines = (
        (
            await session.scalars(
                select(CloudMachine).where(CloudMachine.id.in_(stuck_ids))
            )
        ).all()
        if stuck_ids
        else []
    )
    stuck = {box_keyed_id(key, machine) for machine in machines}
    raised = {
        alert.target_id
        for alert in await open_alerts(session, (Condition.BOX_REMOVAL_STUCK,))
    }
    await session.commit()
    changes = [(target, True) for target in stuck - raised] + [
        (target, False) for target in raised - stuck
    ]
    for target, on in changes:
        try:
            await apply_alert(
                factory, Verdict(Condition.BOX_REMOVAL_STUCK, target, on, None), now
            )
        except Exception:  # noqa: BLE001 -- the sweep carries on
            logger.exception("Could not update a stuck box removal alert")


@router.get("/machines")
async def machines(
    session: Annotated[AsyncSession, Depends(controller_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    scope: Annotated[ControllerScope, Depends(controller_scope)],
    since: Annotated[str | None, Query(max_length=64)] = None,
) -> dict:
    """The machines this controller may act on. A read only: the lifecycle
    sweep runs in Core's own loop (`hosted_sweep`), not on every poll, so a
    controller polling every few seconds costs one read of the machines.

    Without `since`, the whole list, exactly as before cursors. With
    `since=start`, the whole list and a `cursor`; with a cursor sent back as
    `since`, only the machines written since, with `delta: true`, `removed`
    (the ones deleted since) and the next `cursor` (`machine_cursor`). A
    cursor that can't be used is answered as `start` is."""
    reconciler_heard()
    cursor: Cursor | None = None
    previous: Cursor | None = None
    if since is not None:
        # Before the rows are read (`snapshot_cursor`). Without `since`, the
        # answer is exactly what it was before cursors.
        cursor, next_xid = await snapshot_cursor(session, datetime.now(UTC))
        previous = None if since == START else parse_cursor(since)
        if previous is not None and previous.xmin > next_xid:
            previous = None  # from ahead of this database: a restore
        if since != START and previous is None:
            logger.warning("Machine list cursor not usable; sending the whole list.")
    # What this controller is shown: only the machines it may act on.
    query = base_query(scope)
    if previous is None:
        query = query.where(CloudMachine.state != "deleted")
    else:
        query = changed_since(query, previous, LATE_GRACE)
    rows = await session.scalars(
        query.order_by(CloudMachine.created_at).execution_options(
            populate_existing=True
        )
    )
    found = list(rows)
    listed = [machine for machine in found if machine.state != "deleted"]
    response: dict = {"machines": [machine_item(machine) for machine in listed]}
    if box_cluster_on() and scope != "vm":
        # Which boxes the box scaler may report missing: on a box's entry
        # only, so a v1 machine's entry (and a v1 listing) stays as the v1
        # controller reads it.
        expected = await boxes_expected(session, listed)
        for item in response["machines"]:
            if item.get("backend") == "box":
                item["box_expected"] = item["machine_id"] in expected
    # For the operator only (this route takes the controller's token): the
    # server lets every workspace and account claim a machine. Absent when
    # either list narrows it; owners' routes never carry it.
    if (
        box_cluster_on()
        and scope != "vm"
        and open_to_all(settings, config.hosted_launch_capacity)
    ):
        response["open_to_all"] = True
    if cursor is not None:
        response["cursor"] = cursor.encode()
    if previous is not None:
        response["delta"] = True
        response["removed"] = [m.id for m in found if m.state == "deleted"]
    await session.commit()
    return response


@router.get("/pool", dependencies=[Depends(require_box_cluster)])
async def pool(
    session: Annotated[AsyncSession, Depends(box_controller_session)],
) -> dict:
    """The warm pool's boxes, for the box scaler: each
    pool box's id, the namespace Core issued (null until it's made), its
    template revision, and `desired_state`, `running` while requested or
    waiting and `stopped` once retiring. No owner: a pool box has none, and
    `prepare` refuses a pool box id. A claimed box leaves this list and is a
    machine in `/machines`."""
    reconciler_heard()
    rows = await hosted_pool_store.live(session)
    await session.commit()
    return {
        "boxes": [
            {
                "pool_box_id": row.id,
                "namespace": row.namespace,
                "template_revision": row.template_revision,
                "desired_state": "stopped" if row.state == "retiring" else "running",
            }
            for row in rows
        ]
    }


BOX_NOT_BOUND = "The box is still being handed to its person; try again shortly."


async def _locked_machine(
    session: AsyncSession, machine_id: str, scope: ControllerScope, route: str
) -> CloudMachine:
    """The machine, locked, if the calling controller may act on it. One of the
    other kind is answered exactly as a machine that doesn't exist, before
    anything about its state, so the answer doesn't say it's there."""
    machine = await CloudMachineStore().locked(session, machine_id)
    if machine is None or (scope is not None and machine.backend != scope):
        raise refusal(route, "not_found", 404, "Cloud machine not found.")
    return machine


@router.post("/machines/{machine_id}/prepare")
async def prepare(
    machine_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(controller_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    scope: Annotated[ControllerScope, Depends(controller_scope)],
) -> dict:
    """What the machine boots from at its current revision: per workspace it
    serves, the controller it enrolled as there, or, until it has one that is
    not revoked, a one-time code to enroll with. Never a long-lived credential:
    the machine keeps the ones it enrolls with on its own disk."""
    response.headers["Cache-Control"] = "no-store"
    machine = await _locked_machine(session, machine_id, scope, "prepare")
    if machine.state == "deleted" or machine.desired_state == "deleted":
        raise refusal("prepare", "deleted", 409, "machine is deleted")
    if machine.backend == "box" and not await owner_written(session, machine.id):
        # A warm pool box given to its person whose owner isn't written yet
        # (it could still go to the reaper): no code, so nothing can enrol.
        await session.commit()
        raise refusal("prepare", "not_bound", 409, BOX_NOT_BOUND)
    now = datetime.now(UTC)
    controllers = []
    # Why each served workspace got no controller, when it was a pause or turn-off block.
    blocked_reasons: list[StopReason] = []
    for workspace in await workspaces_on(factory, machine.id):
        with tenant_scope(workspace.tenant_id):
            async with factory() as scoped:
                if not await stands_in(scoped, workspace.tenant_id, machine.owner_id):
                    logger.warning(
                        "Cloud machine %s: its owner left workspace %s, so it runs no controller there.",
                        machine.id,
                        workspace.tenant_id,
                    )
                    continue
                # Paused, or turned off in this workspace: no
                # controller and no enrollment code, so nothing new can connect.
                # Box powers only: a v1 machine is never refused for them.
                blocked = (
                    await block_reason_in(scoped, machine.owner_id, workspace.tenant_id)
                    if machine.backend == "box"
                    else None
                )
                if blocked is not None:
                    logger.info(
                        "Cloud machine %s: no controller in workspace %s (%s).",
                        machine.id,
                        workspace.tenant_id,
                        blocked.value,
                    )
                    blocked_reasons.append(blocked)
                    continue
                row = await workspace_on(scoped, machine.id)
                assert row is not None
                controller = await live_controller(scoped, row)
                try:
                    code = (
                        None
                        if controller is not None
                        else await enrollment_code(
                            scoped,
                            row,
                            machine.revision,
                            config.keyring,
                            now,
                            # Fresh codes after expiry: a box's only.
                            fresh=machine.backend == "box",
                        )
                    )
                except CloudEnrollmentUnavailable as error:
                    raise refusal(
                        "prepare", "enrollment_unavailable", 409, str(error)
                    ) from None
                await scoped.commit()
                if code is not None:
                    # For the start's `code_issued` stage.
                    note_code_issued(machine, now)
                controllers.append(
                    {
                        "key": row.id,
                        "id": controller.id if controller is not None else None,
                        "enrollment_code": code,
                    }
                )
    served = {entry["key"] for entry in controllers}
    reports = controller_reports(machine)
    if set(reports) - served:
        # A workspace the machine no longer runs a controller for must not keep
        # it awake with a report that will never be fresh again.
        machine.heartbeat = {
            **(machine.heartbeat or {}),
            "controllers": {
                key: report for key, report in reports.items() if key in served
            },
        }
    if not controllers and blocked_reasons:
        # Paused, or turned off everywhere it serves: nothing
        # to boot, but the box isn't broken. It's left as it is (never marked
        # in error, which the clean-up would act on), and stays stopped.
        await session.commit()
        paused = StopReason.PAUSED_BY_SWITCH in blocked_reasons
        raise refusal(
            "prepare",
            "paused" if paused else "turned_off",
            409,
            MACHINE_PAUSED if paused else MACHINE_TURNED_OFF,
        )
    if not controllers:
        if machine.state != "error":
            _report_failure(session, machine, "owner_left")
        machine.state = "error"
        machine.error = "The cloud machine's owner is no longer a member of any workspace it serves."
        machine.updated_at = now
        await session.commit()
        raise refusal("prepare", "owner_left", 409, machine.error)
    if machine.state == "queued":
        machine.state = "provisioning"
        machine.updated_at = now
    result = {
        "machine_id": machine.id,
        "revision": machine.revision,
        "bundle_revision": machine.revision,
        "api_endpoint": settings.agent_api_endpoint,
        "controllers": controllers,
    }
    await session.commit()
    return result


class CloudErrorCount(BaseModel):
    """How many cloud calls of one kind the reconciler saw fail since it last
    reported, as fixed words only: which call, and what kind of error. Never
    the provider's own code or message."""

    model_config = ConfigDict(extra="forbid")
    call: Literal["launch", "start", "stop", "terminate", "volume", "describe", "other"]
    kind: Literal["capacity", "throttled", "permission", "other"]
    count: int = Field(ge=1, le=1_000_000)


# What a reconciler error can be about, for its count by kind.
ReconcilerErrorKind = Literal["cloud", "core_api", "state", "other"]


class _UpstreamObservation(BaseModel):
    """An observation as upstream reads it, with no v2 fields."""

    model_config = ConfigDict(extra="forbid")
    state: Literal[
        "provisioning",
        "running",
        "error",
        "stopping",
        "stopped",
        "retained",
        "deleting",
        "deleted",
    ]
    revision: int = Field(ge=1)
    error: str | None = Field(default=None, max_length=512)
    error_code: Literal["machine_needs_attention"] | None = None
    data_volume_id: str | None = Field(default=None, max_length=256)
    instance_id: str | None = Field(default=None, max_length=256)
    instance_type: str | None = Field(default=None, max_length=256)
    # The reconciler's errors, as strict types (fixed words, capped counts, no
    # free text): its failed cloud calls by call and kind, and its own errors
    # by kind, since it last reported. Counted, never stored.
    cloud_errors: list[CloudErrorCount] | None = Field(default=None, max_length=28)
    reconciler_errors: (
        dict[ReconcilerErrorKind, Annotated[int, Field(ge=0, le=1_000_000)]] | None
    ) = None


class BoxUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cpu_millicores: int = Field(ge=0, le=1_000_000)
    memory_bytes: int = Field(ge=0, le=1 << 45)
    cpu_limit_millicores: int | None = Field(default=None, ge=0, le=1_000_000)
    memory_limit_bytes: int | None = Field(default=None, ge=0, le=1 << 45)


class StartSteps(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scaled_to_pod_created: float | None = Field(default=None, ge=0, le=3600)
    pod_created_to_scheduled: float | None = Field(default=None, ge=0, le=3600)
    scheduled_to_initialized: float | None = Field(default=None, ge=0, le=3600)
    initialized_to_started: float | None = Field(default=None, ge=0, le=3600)
    started_to_ready: float | None = Field(default=None, ge=0, le=3600)


class Observation(_UpstreamObservation):
    # v2 adds `box_missing`: the box scaler found a made box gone from the
    # cluster (`_box_missing`).
    # v2 also adds `no_room`: the box scaler gave up waiting for room in the
    # cluster (its own, longer, limit), so every machine is full.
    error_code: Literal["machine_needs_attention", "box_missing", "no_room"] | None = (
        None  # type: ignore[assignment]
    )
    # Boxes pushed off their machine since the operator's last accepted
    # observation (its eviction watch). Logged, counted, and kept as times in
    # the heartbeat's `box` key for the hosted alerts; the agents view's `box_moved` for 15 minutes.
    evictions: int | None = Field(default=None, ge=0, le=1_000_000)
    # The box pod's container restarts since the last accepted observation,
    # and the node it runs on (for the restart alert and the operator's Boxes tab).
    restarts: int | None = Field(default=None, ge=0, le=1_000_000)
    node: str | None = Field(default=None, pattern=NODE_NAME, max_length=253)
    # The digest of the box container's image in the live pod, or in the box's
    # pod template while it sleeps, for the version gauge and the operator's
    # Boxes tab. Never a registry or name.
    image: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    # The box scaler: a box still `provisioning` is waiting for room in the
    # cluster (its pod Pending and unschedulable), under its own longer
    # limit. A field, not a state: Core keeps the box provisioning and says
    # so in the owner's `start` (`start.waiting_for_room`).
    waiting_for_room: bool | None = None
    # The box pod's CPU and memory now, and their limits, from the cluster's
    # metrics API. Logged as a security event per observation
    # (`hosted.box_usage`), so a box pinned at its CPU limit can be alerted on;
    # not stored.
    usage: BoxUsage | None = None
    # The box scaler: the cluster's own steps in this box's start, read from
    # its pod's status, sent once with the observation that first reports it
    # running (`observability.hosted.START_STEPS`). Durations only.
    start_steps: StartSteps | None = None


# A box's usage is logged at most once a minute per process, however often the
# scaler observes it.
USAGE_LOG_EVERY_S = 60.0
# Above the box ceiling's limit (50,000). Past it every time is cleared at
# once, so each box is logged once more on its next report: at most one extra
# line a box, and only if there were ever more boxes than this.
USAGE_LOG_MAX_BOXES = 60_000
_usage_logged_at: dict[str, float] = {}
_monotonic = time.monotonic


def usage_due(machine_id: str, now: float) -> bool:
    last = _usage_logged_at.get(machine_id)
    if last is not None and now - last < USAGE_LOG_EVERY_S:
        return False
    if len(_usage_logged_at) > USAGE_LOG_MAX_BOXES:
        _usage_logged_at.clear()
    _usage_logged_at[machine_id] = now
    return True


def _ratio(used: int, limit: int | None) -> float | None:
    return None if not limit else round(used / limit, 3)


ERROR_REPLACING_STATES = {"error", "retained", "deleting", "deleted"}

STALE_ERROR_IGNORED_STATES = {"deleted", "queued", "provisioning"}

# The box scaler gave up waiting for room in the cluster: every machine is
# full. The person sees this, with Retry.
NO_ROOM = "no_room"
NO_ROOM_MESSAGE = (
    "Every machine is busy right now, so your agent couldn't start. "
    "Try again in a few minutes."
)

OBSERVED_ERROR = "The cloud machine could not start. Retry it in Switch Console, or contact your administrator if it keeps failing."


@router.post("/machines/{machine_id}/observation")
async def observe(
    machine_id: str,
    body: Observation,
    session: Annotated[AsyncSession, Depends(controller_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    scope: Annotated[ControllerScope, Depends(controller_scope)],
) -> dict:
    reconciler_heard()
    machine = await _locked_machine(session, machine_id, scope, "observation")
    # Counted once this answer's transaction commits. Every answer from here
    # is a 200 and commits, so the reconciler forgets only what was counted;
    # a batch counts twice only if Core's answer is lost after the commit.
    cloud_errors = [(e.call, e.kind, e.count) for e in body.cloud_errors or []]
    reconciler_errors = dict(body.reconciler_errors or {})
    if cloud_errors or reconciler_errors:

        def count() -> None:
            for call, kind, number in cloud_errors:
                record_cloud_error(call, kind, number)
            if reconciler_errors:
                record_controller_errors(reconciler_errors)

        after_commit(session, count)
    now = datetime.now(UTC)
    if body.evictions:
        # Real whatever the revision: the box restarted without anyone asking.
        record_evictions(body.evictions)
        logger.warning(
            "Cloud machine %s: its box was pushed off its machine %d time(s) since the last observation.",
            machine.id,
            body.evictions,
        )
        # On this cluster a box only moves by eviction, so this is the agents view's `box_moved`,
        # remembered in memory for 15 minutes.
        recent_moves.record(machine.id, now)
    if body.usage is not None and usage_due(machine.id, _monotonic()):
        usage = body.usage
        log_security_event(
            SecuritySignal.HOSTED_BOX_USAGE,
            tenant_id=None,
            actor_user_id=machine.owner_id,
            target_type="cloud_machine",
            target_id=machine.id,
            agent_id=None,
            room_id=None,
            details={
                "cpu_millicores": usage.cpu_millicores,
                "memory_bytes": usage.memory_bytes,
                "cpu_limit_millicores": usage.cpu_limit_millicores,
                "memory_limit_bytes": usage.memory_limit_bytes,
                "cpu_ratio": _ratio(usage.cpu_millicores, usage.cpu_limit_millicores),
                "memory_ratio": _ratio(usage.memory_bytes, usage.memory_limit_bytes),
            },
        )
    # Kept whatever the revision too: they describe the box as it is now.
    box_changed = bool(
        body.evictions or body.restarts or body.node is not None or body.image
    )
    if box_changed:
        machine.heartbeat = with_box_facts(
            machine.heartbeat,
            node=body.node,
            image=body.image,
            restarts=body.restarts,
            evictions=body.evictions,
            now=now,
        )
    steps = body.start_steps.model_dump(exclude_none=True) if body.start_steps else {}
    case = note_start_steps(machine, body.revision) if steps else None
    if case is not None:
        after_commit(session, lambda: record_start_steps(case, steps))
    if body.revision != machine.revision:
        if body.revision > machine.revision:
            logger.warning(
                "Cloud machine %s: ignoring an observation for revision %s, ahead of Core's %s.",
                machine.id,
                body.revision,
                machine.revision,
            )
        elif (
            (body.state == "error" or body.error is not None)
            # A missing box is judged at its own revision only.
            and body.error_code != BOX_MISSING
            and machine.state not in STALE_ERROR_IGNORED_STATES
            and not _box_not_made(machine)
        ):
            if machine.state != "error":
                reason = _observed_failure(body.error_code)
                _report_failure(
                    session,
                    machine,
                    reason,
                    finer=_observed_finer(
                        machine, reason, no_room=body.error_code == NO_ROOM
                    ),
                )
                # Only when it goes to error: a repeated stale report doesn't
                # move the time the grace period counts from.
                machine.updated_at = now
            machine.state = "error"
            machine.error = (
                NO_ROOM_MESSAGE
                if body.error_code == NO_ROOM
                else body.error or OBSERVED_ERROR
            )
            machine.error_code = body.error_code
        # Commits even with nothing changed, so the error counts above count,
        # and box facts are kept whichever branch ran, an ignored observation too.
        await session.commit()
        return machine_item(machine)
    if body.error_code == BOX_MISSING and machine.backend == "box":
        ask_again = await _box_missing(session, factory, config, settings, machine, now)
        await session.commit()
        if ask_again:
            await _ask_again_for_missing_box(factory, machine.id, config, settings, now)
            machine = await _locked_machine(session, machine_id, scope, "observation")
            await session.commit()
        return machine_item(machine)
    if (
        body.state == "stopped"
        and machine.backend == "box"
        and machine.desired_state == "deleted"
        and machine.state != "deleted"
    ):
        # The box scaler never deletes a box: at 0 it reports `stopped`, so
        # that's when a box machine wanted deleted counts as deleted, whatever
        # state (an error included) it was in. Its disk is still there, and
        # `box_deleted` records that it needs removing. Its controllers are
        # revoked first, whatever wanted it deleted and whether or not that
        # path's own revoke was made: a revoke that fails fails the report,
        # which the scaler makes again, so no box counts deleted with a live
        # credential on its disk.
        await _revoke_box_controllers(
            factory, machine, await workspaces_on(factory, machine.id, every_row=True)
        )
        await box_deleted(session, machine, now)
        await session.commit()
        return machine_item(machine)
    if body.state == "running":
        # A box whose start was given up on but that came up anyway, within
        # the grace period: its start after all (`recover_late_start`).
        recover_late_start(machine, now)
    if machine.state == "deleted" or (
        machine.state == "error" and body.state not in ERROR_REPLACING_STATES
    ):
        await session.commit()
        return machine_item(machine)
    for field in ("data_volume_id", "instance_id", "instance_type"):
        if (value := getattr(body, field)) is not None:
            setattr(machine, field, value)
    previous = machine.state
    if body.state == "running":
        if machine.state != "ready":
            machine.state = "provisioning"
            if machine.running_observed_at is None:
                machine.running_observed_at = now
            # A box whose controller already reported at this revision
            # is ready now, not at its next report.
            await ready_if_both_signals(
                session, machine, now, reported_now=False, factory=factory
            )
    elif body.state == "provisioning":
        if machine.state != "ready":
            machine.state = "provisioning"
    elif body.state == "error":
        # A box Core found never made keeps that finding, counted once
        # already: a later error report doesn't replace or recount it.
        if not _box_not_made(machine):
            if machine.state != "error":
                reason = _observed_failure(body.error_code)
                _report_failure(
                    session,
                    machine,
                    reason,
                    finer=_observed_finer(
                        machine, reason, no_room=body.error_code == NO_ROOM
                    ),
                )
            machine.state = "error"
            machine.error = (
                NO_ROOM_MESSAGE
                if body.error_code == NO_ROOM
                else body.error or OBSERVED_ERROR
            )
            machine.error_code = body.error_code
    else:
        machine.state = body.state
        machine.error = None
        machine.error_code = None
    # The box scaler's waiting-for-room word, kept at this revision only
    # while it says `provisioning` with it.
    note_waiting_for_room(
        machine, body.state == "provisioning" and body.waiting_for_room is True, now
    )
    if machine.state != previous:
        machine.updated_at = now
    await session.commit()
    return machine_item(machine)


async def _box_missing(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    settings: HostedControllerSettings,
    machine: CloudMachine,
    now: datetime,
) -> bool:
    """The box scaler found the machine's made box missing from the cluster,
    at its current revision. Returns whether to ask for a new box, once this
    transaction commits. The caller holds the machine's lock and commits.

    - **Counted only for a box Core counts as made** (`box_expected`), still
      wanted running and not in error: a late or repeated report, or one for
      a box still being made, changes nothing.
    - **Recorded** as a `missing` result on its provision.
    - **Asked for again at most once per revision**, and never for a box
      whose disk is named for removal, one with a controller someone
      revoked, or an owner who may no longer have a box (off the lists,
      paused or turned off). Otherwise the machine goes to error, counted
      once as `failed`/`box_missing`, and the owner's Retry asks again.
    - **Only on that one re-ask** (and a Retry) are its controllers revoked
      and its codes forgotten (`forget_missing_box`)."""
    if machine.desired_state != "running" or machine.state in ("deleted", "error"):
        return False
    already = await missing_at_revision(session, machine.id, machine.revision)
    if not await record_box_missing(session, machine):
        return False
    logger.warning(
        "Cloud machine %s: the box scaler reports its box missing from the cluster.",
        machine.id,
    )
    workspaces = await workspaces_on(factory, machine.id)
    ask_again = (
        not already
        and not await removal_pending(session, machine.id)
        and not await _a_box_controller_revoked(factory, workspaces)
        # The owner still may have a box: the lists, pause and turn-off.
        and await box_allowed(factory, config, settings, machine)
    )
    machine.running_observed_at = None
    if not ask_again:
        box_missing_error(session, machine, now)
        return False
    await forget_missing_box(factory, machine, workspaces, by="re_ask")
    machine.heartbeat = None
    machine.heartbeat_at = None
    machine.state = "queued"
    machine.error = None
    machine.error_code = None
    machine.updated_at = now
    # The new box's start is timed, and shown as starting, from now.
    note_start_click(machine, now)
    return True


async def _ask_again_for_missing_box(
    factory: async_sessionmaker[AsyncSession],
    machine_id: str,
    config: SwitchConfig,
    settings: HostedControllerSettings,
    now: datetime,
) -> None:
    """Ask for a new box through every gate (`ask_for_box`). When a gate
    closed since `_box_missing` checked it, the machine goes to error as
    `box_missing`. A cap only delays it: the sweep asks again."""
    asked = await ask_for_box(
        factory, machine_id=machine_id, config=config, settings=settings, now=now
    )
    if asked is not None:
        return
    with no_tenant():
        async with factory() as session:
            machine = await CloudMachineStore().locked(session, machine_id)
            # Still waiting: not since moved on, or marked not made for want
            # of a keyed-id key.
            if machine is not None and machine.state == "queued":
                box_missing_error(session, machine, now)
            await session.commit()


async def _a_box_controller_revoked(
    factory: async_sessionmaker[AsyncSession], workspaces: list[WorkspaceOnMachine]
) -> bool:
    """Whether any of the machine's workspace controllers has been revoked
    (or is gone), each read with its workspace bound."""
    for workspace in workspaces:
        if workspace.controller_id is None:
            continue
        async with tenant_session(factory, workspace.tenant_id) as scoped:
            controller = await scoped.scalar(
                select(AgentController).where(
                    AgentController.tenant_id == workspace.tenant_id,
                    AgentController.id == workspace.controller_id,
                )
            )
            await scoped.commit()
        if controller is None or controller.revoked_at is not None:
            return True
    return False


def _box_not_made(machine: CloudMachine) -> bool:
    """Core marked it: its box was asked for and never made (box_provision)."""
    return machine.state == "error" and machine.error_code == BOX_NOT_MADE


# A cluster report is at most `cluster_report.MAX_NODES` nodes (each at most
# about 450 bytes: 2.3 MB at 5,000) and a short list of services; this is above
# that, under the 4 MiB every request is held to (`request_max_bytes`), and is
# checked before anything is parsed.
MAX_CLUSTER_REPORT_BYTES = 3 * 1024 * 1024


async def _capped_body(request: Request, cap: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > cap):
        raise HTTPException(413, "The cluster report is too large.")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            raise HTTPException(413, "The cluster report is too large.")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/cluster", dependencies=[Depends(require_box_cluster)])
async def cluster_report(
    request: Request,
    _session: Annotated[AsyncSession, Depends(box_controller_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> dict:
    """The operator's cluster report, every 30 s: each node's zone,
    memory and safety-check state, and each shared service's copies.

    Strict, capped, and never echoed: a refusal says which check failed, not
    what was sent. It's kept as the latest report for the Machines tab, and
    the machine and service alerts (A3, A4, A6) are decided on it here.
    """
    raw = await _capped_body(request, MAX_CLUSTER_REPORT_BYTES)
    try:
        report = ClusterReport.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "The cluster report isn't valid.") from None
    if any(service.name not in SHARED_SERVICES for service in report.services):
        raise HTTPException(422, "The cluster report names a service not on the list.")
    keep_cluster_report(report)
    written = 0
    if config.hosted_agents_enabled:
        written = await apply_verdicts(
            factory, cluster_verdicts(report), CLUSTER_CONDITIONS
        )
    return {"kept": True, "alerts_written": written}

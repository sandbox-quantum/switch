import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.box_cluster import box_cluster_on, require_box_cluster
from switch_core.config import SwitchConfig
from switch_core.db.models import (
    AgentController,
    CloudMachine,
    MachineWorkspace,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_controller_operation_store import (
    AgentControllerOperationStore,
)
from switch_core.db.stores.hosted_machine_store import (
    MACHINE_CONNECT_TIMEOUT,
    MACHINE_MIGRATING,
    MACHINE_PAUSED,
    MACHINE_STOPPED_BY_ADMIN,
    MACHINE_TURNED_OFF,
    CloudMachineConflict,
    CloudMachineStore,
    PersonBoxesFull,
    admin_stopped,
    claim_conflict,
    idle_sleeping,
    lock_claims,
    managed_agent_ids,
    owner_stopped,
    refuse_if_deleting,
    workspace_on,
    workspaces_on,
)
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.cloud_controllers import (
    STALLED_START,
    box_starting,
    forget_missing_box,
    note_start_click,
    revoke_machine_controller,
    start_stalled,
    start_summary,
    waiting_for_room,
    wake_controller_machine,
    workspace_reported,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_config,
    get_session,
    get_session_factory,
)
from switch_core.gateway.hosted_refusals import refusal
from switch_core.logging_context import STRUCTURED_FIELDS
from switch_core.observability.hosted import (
    record_machine_event,
    record_pool_claim,
    record_pool_fallback,
    record_route_refusal,
)
from switch_core.providers.hosted import (
    NOT_AVAILABLE,
    HostedControllerSettings,
    machines_tenant_allowed,
    machines_user_allowed,
)
from switch_core.telemetry import emit_after_commit
from switch_core.visibility.box_provision import (
    BOX_MISSING,
    ask_for_box,
    pool_pick_for,
    provision_open,
    refill_after_claim,
)
from switch_core.visibility.box_update_now import (
    NOT_FOUND,
    TOO_MANY,
    PressRefused,
    busy_agents_on,
    press,
    too_many_presses,
    version_view,
)
from switch_core.visibility.dependencies import process_keyed_id_key
from switch_core.visibility.hosted_access import block_reason_in
from switch_core.visibility.reason_codes import StopReason

logger = logging.getLogger(__name__)

# The operations its owner's provider setup sends a machine, which wait for it.
PROVIDER_SETUP_KINDS = ("provider.recheck", "provider.login", "provider.check_login")

router = APIRouter(prefix="/hosted-machines")

RETIRED_STATES = frozenset({"retained", "deleting", "deleted"})

MACHINES_DISABLED = NOT_AVAILABLE


def hosted_settings(request: Request) -> HostedControllerSettings | None:
    return cast(
        HostedControllerSettings | None, request.app.state.hosted_controller_settings
    )


def controller_settings(request: Request) -> HostedControllerSettings:
    settings = hosted_settings(request)
    if settings is None:
        raise HTTPException(503, MACHINES_DISABLED)
    return settings


def machines_enabled(
    config: SwitchConfig,
    settings: HostedControllerSettings,
    user_id: str,
    *,
    on_v1: bool,
) -> bool:
    """Whether this account, in the bound tenant, may use cloud machines on
    this server. An account off `allowed_user_ids` gets the same answer as a
    workspace off `allowed_tenant_ids`, so neither tells it which list it
    missed. `on_v1` is whether the person has a live v1 machine, which the lists
    read as before boxes (`_admits`). A person without one also needs a box
    cluster (`ensure_machine`): no v1 machine is ever made."""
    return (
        config.hosted_agents_enabled
        and config.hosted_launch_capacity > 0
        and machines_tenant_allowed(settings, require_tenant_id(), for_v1=on_v1)
        and machines_user_allowed(settings, user_id, for_v1=on_v1)
    )


def _usage(heartbeat: dict | None, key: str) -> dict | None:
    reading = None if heartbeat is None else heartbeat.get(key)
    if reading is None:
        return None
    usage = {
        "total_bytes": reading["total_bytes"],
        "available_bytes": reading["available_bytes"],
    }
    # Which disk it is: "workspace" (the agents' volume) or "unknown"; absent
    # from older boxes. The apps show a disk only for "workspace".
    if reading.get("scope") in ("workspace", "unknown"):
        usage["scope"] = reading["scope"]
    return usage


# Bounds for what Your cloud reads back from the stored report: the same as
# the status schema's, so a figure outside them reads as not reported.
_MAX_BYTES = 1 << 50
_MAX_SESSIONS = 1000


def _bounded(value: object, top: int, *, low: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= top else None


def your_cloud(status: dict | None) -> dict:
    """Your cloud's figures, from the workspace controller's last report: room
    to work and sessions awake. Each is null when the report doesn't carry it."""
    machine = (status or {}).get("machine")
    machine = machine if isinstance(machine, dict) else {}
    total = _bounded(machine.get("mem_total_bytes"), _MAX_BYTES, low=1)
    free = _bounded(machine.get("mem_free_bytes"), _MAX_BYTES)
    running = _bounded(machine.get("sessions_running"), _MAX_SESSIONS)
    most = _bounded(machine.get("sessions_max"), _MAX_SESSIONS)
    return {
        "room": None
        if total is None or free is None
        else {"used_bytes": max(0, total - free), "total_bytes": total},
        "awake": None
        if running is None or most is None
        else {"running": running, "max": most},
    }


WORKSPACE_CONNECT_TIMEOUT = (
    "The cloud machine started, but its controller for this workspace did not "
    "connect to Switch within 10 minutes. Retry it in Switch Console, or ask your "
    "administrator to check the machine's startup logs."
)


def workspace_state(
    machine: CloudMachine,
    workspace: MachineWorkspace,
    now: datetime,
    controller: AgentController | None = None,
) -> tuple[str, str | None]:
    """The machine's state as the bound workspace sees it, and why it is in
    error: a ready machine is still starting here until this workspace's
    controller has reported, and in error if it never does. A machine on its
    way down is as it is everywhere."""
    if (
        machine.state != "ready"
        or machine.desired_state != "running"
        or workspace_reported(machine, workspace.id, controller)
    ):
        return machine.state, machine.error
    if (
        machine.running_observed_at is not None
        and now - machine.running_observed_at > MACHINE_CONNECT_TIMEOUT
    ):
        return "error", WORKSPACE_CONNECT_TIMEOUT
    return "provisioning", None


def state_here(
    machine: CloudMachine,
    workspace: MachineWorkspace,
    now: datetime,
    controller: AgentController | None,
    boxes: bool,
) -> tuple[str, str | None]:
    """`workspace_state`, and still starting while an operator moves the
    machine to a box: the agents stay on the v1 controller until the copy is
    verified, so the box isn't ready for them, whatever its first start
    reports. `boxes` is whether the server runs a box cluster."""
    state, error = workspace_state(machine, workspace, now, controller)
    if boxes and workspace.moving_from_controller_id is not None and state == "ready":
        return "provisioning", error
    return state, error


def machine_rest(
    machine: CloudMachine,
    workspace: MachineWorkspace,
    controller: AgentController,
    now: datetime,
) -> dict:
    """What of the machine says whether the device it enrolled as rests
    (asleep, put away, stopped, waking), as the bound workspace sees it: the
    fields of `machine_summary` the apps' `cloudMachineRest` reads and nothing
    more, so it may be shown to whoever sees the device. `controller` is the
    device: the workspace's controller on the machine."""
    boxes = box_cluster_on()
    state, _error = state_here(
        machine, workspace, now, controller if boxes else None, boxes
    )
    start = start_summary(machine) if boxes else None
    return {
        "state": state,
        "desired_state": machine.desired_state,
        "sleeping": idle_sleeping(machine),
        "stopped_by_admin": admin_stopped(machine),
        "error_code": machine.error_code,
        "retain_until": None
        if machine.retain_until is None
        else machine.retain_until.isoformat(),
        "backend": machine.backend,
        "start": None if start is None else {"kind": start["kind"]},
    }


async def machine_summary(
    session: AsyncSession, machine: CloudMachine, workspace: MachineWorkspace
) -> dict:
    """The machine as its owner sees it from the bound workspace: `agents` are
    the workspace's managed agents placed on the controller the machine
    enrolled as here, `controller_id` (null until it has)."""
    now = datetime.now(UTC)
    # Without a box cluster, the summary is exactly as before boxes.
    boxes = box_cluster_on()
    controller = (
        None
        if not boxes or workspace.controller_id is None
        else await session.get(
            AgentController, workspace.controller_id, populate_existing=True
        )
    )
    state, error = state_here(machine, workspace, now, controller, boxes)
    held_on = workspace.moving_from_controller_id if boxes else None
    return {
        "machine_id": machine.id,
        "state": state,
        "desired_state": machine.desired_state,
        "stop_reason": _wire_stop_reason(machine, boxes),
        "stopped_by_admin": admin_stopped(machine),
        "sleeping": idle_sleeping(machine),
        "revision": machine.revision,
        "instance_type": machine.instance_type,
        "error": error,
        "error_code": machine.error_code,
        "retain_until": None
        if machine.retain_until is None
        else machine.retain_until.isoformat(),
        "heartbeat_at": None
        if machine.heartbeat_at is None
        else machine.heartbeat_at.isoformat(),
        "disk": _usage(machine.heartbeat, "disk"),
        "memory": _usage(machine.heartbeat, "memory"),
        "agents": await managed_agent_ids(
            session, held_on if held_on is not None else workspace.controller_id
        ),
        "controller_id": workspace.controller_id,
        # `vm` or `box`: Console shows the box card and states only for a box.
        # Without a box cluster, absent, as before boxes.
        **({"backend": machine.backend} if boxes else {}),
        # A box still starting: `{kind, since}`, else null. Without a box
        # cluster, absent.
        **({"start": start_summary(machine)} if boxes else {}),
        # Your cloud: from this workspace's controller only.
        **(
            your_cloud(None if controller is None else controller.status)
            if boxes
            else {}
        ),
    }


def _wire_stop_reason(machine: CloudMachine, boxes: bool) -> str | None:
    """`stop_reason` as Console reads it, which takes only `idle` or `owner`:
    an administrator's stop shows there as the owner's, for builds that predate
    `stopped_by_admin`, and so do a pause, a turn-off and a move's hold:
    stopped, and a start is refused with the block's own words. Why it's blocked comes from the stop
    reason codes."""
    if admin_stopped(machine):
        return "owner" if machine.desired_state == "stopped" else None
    if boxes and machine.stop_reason in (
        "paused",
        "turned_off",
        "migration",
        "suspended",
    ):
        return "owner"
    return machine.stop_reason


# What a person with no cloud machine is told on a server with no box cluster:
# no v1 machine is ever made, and there is nothing to make a box on yet.
BOXES_NOT_YET = "Hosted agents aren't available here yet."


def _on_v1(machine: CloudMachine | None) -> bool:
    """Whether the person's live machine is a v1 one, which keeps serving them."""
    return machine is not None and machine.backend == "vm"


class MachineUnavailable(Exception):
    """This server offers the bound tenant no cloud machines; the message is the 503 detail."""


async def _may_have(
    session: AsyncSession,
    config: SwitchConfig,
    settings: HostedControllerSettings,
    owner_id: str,
    *,
    on_v1: bool,
) -> None:
    """Refuse the person a machine the server doesn't offer them.

    The box cluster is checked before the lists, so its answer says nothing
    about them. A person with a live v1 machine keeps being served by it, on
    v1's reading of the lists; anyone else needs a box, on the closed reading.
    A v1 machine is never refused for a box power; a box turned off in this
    workspace by its admin is. A pause is refused by the claim itself
    (`claim_conflict`).
    """
    if not box_cluster_on() and not on_v1:
        raise MachineUnavailable(BOXES_NOT_YET)
    if not machines_enabled(config, settings, owner_id, on_v1=on_v1):
        raise MachineUnavailable(MACHINES_DISABLED)
    if (
        not on_v1
        and await block_reason_in(session, owner_id, require_tenant_id())
        is StopReason.TURNED_OFF_BY_ADMIN
    ):
        raise CloudMachineConflict(MACHINE_TURNED_OFF)


async def ensure_machine(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    owner_id: str,
    config: SwitchConfig,
    settings: HostedControllerSettings | None,
) -> tuple[CloudMachine, MachineWorkspace]:
    """The owner's machine, claimed or joined by the bound workspace and
    started, so it warms before an agent needs it.

    A machine its owner stopped, or one in error or being removed, is
    returned as it is when it already serves the workspace.
    Raises `MachineUnavailable` when the server offers the tenant no cloud
    machines and `CloudMachineConflict` when none can be had. The caller
    commits.
    """
    if settings is None:
        raise MachineUnavailable(MACHINES_DISABLED)
    machines = CloudMachineStore()
    tenant_id = require_tenant_id()
    on_v1 = _on_v1(await machines.live_for(session, owner_id, tenant_id))
    await _may_have(session, config, settings, owner_id, on_v1=on_v1)
    await lock_claims(session)
    await refuse_if_deleting(session, owner_id)
    existing = await machines.live_for(session, owner_id, tenant_id)
    workspace = None
    if on_v1 and not _on_v1(existing):
        # Again under the claims lock: a v1 machine deleted meanwhile leaves
        # only a box, which v1's reading of the lists never grants.
        await _may_have(session, config, settings, owner_id, on_v1=False)
    if existing is not None:
        existing = await machines.locked(session, existing.id)
        workspace = (
            None if existing is None else await workspace_on(session, existing.id)
        )
        if (
            existing is not None
            and workspace is not None
            and (
                owner_stopped(existing)
                or claim_conflict(existing, datetime.now(UTC)) is not None
            )
        ):
            return existing, workspace
    pool_pick = pool_pick_for(config, settings)
    claimed = await machines.claim(
        session,
        factory,
        owner_id=owner_id,
        capacity=config.hosted_launch_capacity,
        now=datetime.now(UTC),
        # A user keeps one machine id for life, so the box made for them
        # matches the namespace they already have.
        revoke=revoke_machine_controller,
        per_workspace=config.hosted_launch_capacity_per_workspace,
        per_person=config.hosted_boxes_per_person,
        # The warm pool (T1): a brand-new box takes a waiting pool box when
        # one is free. None with no pool, so every box is made.
        pool_pick=pool_pick,
    )
    if claimed.change is not None:
        emit_after_commit(
            session,
            current_telemetry(),
            "cloud_machine_requested",
            {"change": claimed.change},
        )
        record_machine_event(
            session, "requested", claimed.change, claimed.machine.backend
        )
    if (
        claimed.change == "new"
        and claimed.machine.backend == "box"
        and config.hosted_pool_size > 0
    ):
        record_pool_claim(session, "pool" if claimed.from_pool else "fallback")
        # The pool pick logs and counts its own reasons; these two it never sees.
        if claimed.revived:
            record_pool_fallback(session, "revived")
        elif pool_pick is None:
            record_pool_fallback(session, "pool_off")
    return claimed.machine, claimed.workspace


async def _owned(
    session: AsyncSession, machine_id: str, owner_id: str
) -> tuple[CloudMachine, MachineWorkspace]:
    """The owner's machine, as it serves the bound workspace. A box is the
    bound workspace's own (`tenant_id`): another of the owner's boxes, in a
    workspace of theirs this request isn't bound to, is not found here, as
    someone else's machine is. A v1 machine serves every workspace it's in."""
    machine = await CloudMachineStore().owned(session, machine_id, owner_id)
    if (
        machine is not None
        and machine.backend == "box"
        and machine.tenant_id != require_tenant_id()
    ):
        machine = None
    workspace = None if machine is None else await workspace_on(session, machine.id)
    if machine is None or workspace is None:
        raise HTTPException(404, "Cloud machine not found.")
    return machine, workspace


async def warm_after_sign_in(
    factory: async_sessionmaker[AsyncSession],
    user_id: str,
    tenant_id: str | None,
    config: SwitchConfig,
    settings: HostedControllerSettings | None,
) -> None:
    """Starts the person's cloud machine in the workspace a sign-in lands in,
    where cloud machines are offered, so it is warming before the
    dashboard first loads. A sign-in with no workspace yet, or a workspace
    that may have none, starts nothing; one that cannot be had is logged and
    never fails the sign-in, and the dashboard says why when it asks again.
    With a warm pool, a sign-in starts nothing, as a sign-up doesn't: a pool
    box goes to a person at their first start."""
    if not config.hosted_agents_enabled or settings is None or tenant_id is None:
        return
    if box_cluster_on() and config.hosted_pool_size > 0:
        return
    async with tenant_session(factory, tenant_id) as session:
        on_v1 = _on_v1(await CloudMachineStore().live_for(session, user_id, tenant_id))
        if not (box_cluster_on() or on_v1) or not machines_enabled(
            config, settings, user_id, on_v1=on_v1
        ):
            return
        try:
            await ensure_machine(session, factory, user_id, config, settings)
        except (MachineUnavailable, CloudMachineConflict) as error:
            await session.rollback()
            logger.warning(
                "Signed-in user %s has no cloud machine warming: %s", user_id, error
            )
            return
        await session.commit()


@router.get("")
async def owned_machines(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    settings: Annotated[HostedControllerSettings | None, Depends(hosted_settings)],
) -> dict:
    """The owner's machine in the bound workspace: their box in it, or their
    v1 machine where it serves it. Each workspace has its own box, so another
    workspace's box is never listed here. `available` says whether the bound
    workspace may claim one here at all, so a client can offer cloud agents
    only where claiming one can work."""
    machine = await CloudMachineStore().live_for(session, user.id, require_tenant_id())
    on_v1 = _on_v1(machine)
    available = (
        settings is not None
        and (box_cluster_on() or on_v1)
        and machines_enabled(config, settings, user.id, on_v1=on_v1)
    )
    # Whether the owner already has a box in another workspace, so getting
    # started here can say each workspace signs in once: a yes or no, never
    # which workspace.
    tenant_id = require_tenant_id()
    box_elsewhere = any(
        other.backend == "box" and other.tenant_id != tenant_id
        for other in await CloudMachineStore().live_of_owner(session, user.id)
    )
    workspace = None if machine is None else await workspace_on(session, machine.id)
    if machine is None or workspace is None:
        return {"available": available, "machines": [], "box_elsewhere": box_elsewhere}
    return {
        "available": available,
        "machines": [
            await _with_version(session, factory, machine, workspace, user.id)
        ],
        "box_elsewhere": box_elsewhere,
    }


# `response_model=None`: it answers a JSON body, or the refusal's own (`PersonBoxesFull`).
@router.post("/ensure", response_model=None)
async def ensure(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    settings: Annotated[HostedControllerSettings | None, Depends(hosted_settings)],
) -> dict | JSONResponse:
    return await _ensure_for(session, factory, user, config, settings)


async def _ensure_for(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    user: User,
    config: SwitchConfig,
    settings: HostedControllerSettings | None,
) -> dict | JSONResponse:
    """The owner's claim, as `/ensure` makes it: every gate of a claim (the
    owner's own machine only, pause and suspension, the launch capacity, the
    per-workspace limit, the box ceiling), then the box asked for. A retained
    box comes back this way, whether from `/ensure` or its Start."""
    try:
        machine, workspace = await ensure_machine(
            session, factory, user.id, config, settings
        )
    except MachineUnavailable as error:
        raise refusal("ensure", "unavailable", 503, str(error)) from None
    except PersonBoxesFull as error:
        # Console words it by code, with the limit; waiting won't free a box.
        record_route_refusal("ensure", error.code)
        return JSONResponse(
            status_code=409,
            content={"detail": str(error), "code": error.code, "max": error.limit},
        )
    except CloudMachineConflict as error:
        raise refusal("ensure", "conflict", 409, str(error)) from None
    # The person opening hosted agents starts a box start's clock.
    note_start_click(machine, datetime.now(UTC))
    await session.commit()
    # A new user's machine asks for its box, just after the claim commits.
    await ask_for_box(
        factory,
        machine_id=machine.id,
        config=config,
        settings=settings,
        now=datetime.now(UTC),
    )
    # A pool box it took is replaced at once, not at the next sweep.
    await refill_after_claim(factory, config, machine.id, datetime.now(UTC))
    return await machine_summary(session, machine, workspace)


@router.post("/wake")
async def wake(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    """The owner came back to an app (a window took focus, a page loaded):
    their machine in the bound workspace, woken if it was put to sleep when
    idle and kept awake otherwise, as a message to one of its agents would
    (`wake_controller_machine`). A machine they stopped, or one paused,
    turned off, retained or on its way out, is left as it is. `machine` is
    null when they have none here, or none enrolled yet."""
    machine = await CloudMachineStore().live_for(session, user.id, require_tenant_id())
    workspace = None if machine is None else await workspace_on(session, machine.id)
    if workspace is None or workspace.controller_id is None:
        return {"machine": None}
    woken = await wake_controller_machine(
        session, workspace.controller_id, datetime.now(UTC), "returned"
    )
    await session.commit()
    if woken is None:
        return {"machine": None}
    return {"machine": await machine_summary(session, woken, workspace)}


@router.get("/{machine_id}")
async def status(
    machine_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> dict:
    machine, workspace = await _owned(session, machine_id, user.id)
    return await _with_version(session, factory, machine, workspace, user.id)


async def _with_version(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    machine: CloudMachine,
    workspace: MachineWorkspace,
    viewer_id: str,
) -> dict:
    """`machine_summary`, with the box's `version` (`box_update_now`) on a
    server with a box cluster, its busy agents counted in every workspace the
    box serves. Absent for a v1 machine and without a box cluster, so a
    client from before reads what it always did."""
    summary = await machine_summary(session, machine, workspace)
    if box_cluster_on() and machine.backend == "box":
        now = datetime.now(UTC)
        version = await version_view(session, machine, workspace, viewer_id, now)
        version["busy_agents"] = await busy_agents_on(factory, machine.id, now)
        summary["version"] = version
    return summary


class MachineUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["when_idle", "now"]
    # Whether the person's dialog showed agents busy: `now` stops running
    # turns only when it did (the server decides from its own view).
    seen_busy: bool
    # With `when_idle` on an update that is `still_busy`: wait again.
    keep_waiting: bool = False
    # The release the person's page offered (its `version.target`), where the
    # app says: a press for another is refused `target_changed`. Never an
    # image or digest; optional, as an app from before doesn't send it.
    target: str | None = Field(default=None, max_length=32)


# A box route: without a box cluster it answers as a route that isn't there.
@router.post(
    "/{machine_id}/update",
    status_code=202,
    response_model=None,
    dependencies=[Depends(require_box_cluster)],
)
async def update_now(
    machine_id: str,
    body: MachineUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> JSONResponse:
    """Update the cloud device now, or once its agents are idle
    (`box_update_now`): 202 with its `version` and whether `now` was taken
    as `when_idle` (`downgraded`). Only its owner may; refusals answer a
    plain `detail` and a fixed `code`: 429 `limit` (too many presses a
    minute, counted first), 404 `not_found` (not a box in the caller's
    workspace, or not theirs: as the lifecycle route answers, before any
    lock or audit), 409 `not_available` or `target_changed`, 429
    `daily_limit` or `busy`. A press while one is under way answers 202 with
    it. Its cookie is held to the gateway's Origin check
    (`origin_check.OriginCheckMiddleware`), as every change is."""
    now = datetime.now(UTC)
    if await too_many_presses(session, user.id, now):
        record_route_refusal("update", "limit")
        return JSONResponse(
            status_code=429, content={"detail": TOO_MANY, "code": "limit"}
        )
    # Read without a lock: someone else's, or no box here, takes none.
    found = await session.get(CloudMachine, machine_id)
    if (
        found is None
        or found.backend != "box"
        or found.tenant_id != require_tenant_id()
        or found.owner_id != user.id
    ):
        record_route_refusal("update", "not_found")
        return JSONResponse(
            status_code=404, content={"detail": NOT_FOUND, "code": "not_found"}
        )
    machine = await CloudMachineStore().locked(session, machine_id)
    workspace = None if machine is None else await workspace_on(session, machine.id)
    if machine is None or workspace is None:
        record_route_refusal("update", "not_found")
        return JSONResponse(
            status_code=404, content={"detail": NOT_FOUND, "code": "not_found"}
        )
    try:
        pressed = await press(
            session,
            machine,
            workspace,
            user.id,
            body.mode,
            body.seen_busy,
            body.keep_waiting,
            body.target,
            bool(await busy_agents_on(factory, machine.id, now)),
            process_keyed_id_key(),
            now,
        )
    except PressRefused as refused:
        await session.commit()
        record_route_refusal("update", refused.code)
        return JSONResponse(
            status_code=refused.status,
            content={"detail": refused.detail, "code": refused.code},
        )
    await session.commit()
    return JSONResponse(
        status_code=202,
        content={
            "version": {
                **await version_view(session, machine, workspace, user.id, now),
                "busy_agents": await busy_agents_on(factory, machine.id, now),
            },
            "downgraded": pressed.downgraded,
        },
    )


class MachineLifecycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["stop", "start", "retry"]
    revision: int = Field(ge=1)


@router.post("/{machine_id}/lifecycle", response_model=None)
async def lifecycle(
    machine_id: str,
    body: MachineLifecycleRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    settings: Annotated[HostedControllerSettings | None, Depends(hosted_settings)],
) -> dict | JSONResponse:
    machines = CloudMachineStore()
    route = body.action
    try:
        _machine, workspace = await _owned(session, machine_id, user.id)
    except HTTPException:
        record_route_refusal(route, "not_found")
        raise
    if (
        body.action == "start"
        and _machine.backend == "box"
        and _machine.desired_state == "retained"
        and _machine.state != "error"
    ):
        # Start on a box that was put away brings it back as `/ensure` does,
        # through the same claim and every one of its limits, rather than
        # refusing it. A v1 machine, and a box in error (Retry's), are as
        # before. Before taking the machine's lock: a claim takes the
        # claims lock first, then the machine's.
        ensured = await _ensure_for(session, factory, user, config, settings)
        if isinstance(ensured, JSONResponse):
            return ensured
        return {"machine": ensured}
    machine = await machines.locked(session, machine_id)
    assert machine is not None
    if admin_stopped(machine):
        raise refusal(route, "admin_stopped", 409, MACHINE_STOPPED_BY_ADMIN)
    now = datetime.now(UTC)
    if (
        body.action == "retry"
        and machine.revision == body.revision + 1
        and _started_over_just_now(machine, now)
    ):
        # The same Retry again (a second click, another window): its start
        # was started over already, so there is nothing more to do.
        await session.commit()
        return {"machine": await machine_summary(session, machine, workspace)}
    # One revision on from what the caller saw is taken in two cases: the
    # sweep put it to sleep since, or (for Start) something started it since,
    # as its owner coming back does (`wake`). That Start then has nothing left
    # to do and says so, where a refusal would read as the box not starting.
    one_on = machine.revision == body.revision + 1
    started_since = body.action == "start" and machine.desired_state == "running"
    if machine.revision != body.revision and not (
        one_on and (idle_sleeping(machine) or started_since)
    ):
        raise refusal(route, "revision_mismatch", 409, "revision mismatch")
    retrying_retire = (
        body.action == "retry"
        and machine.state == "error"
        and machine.desired_state == "retained"
    )
    if not retrying_retire and (
        machine.state in RETIRED_STATES or machine.desired_state in RETIRED_STATES
    ):
        raise refusal(
            route,
            "deleted" if machine.desired_state == "deleted" else "retained",
            409,
            f"machine is {machine.desired_state}",
        )
    # Paused, or turned off here: every action is refused, so the owner can't
    # undo an operator's pause or an admin's switch.
    blocked = (
        await block_reason_in(session, user.id, workspace.tenant_id)
        if machine.backend == "box"
        else None
    )
    if blocked is StopReason.PAUSED_BY_SWITCH or machine.stop_reason in (
        "paused",
        "suspended",
    ):
        raise refusal(route, "paused", 409, MACHINE_PAUSED)
    if blocked is StopReason.TURNED_OFF_BY_ADMIN or machine.stop_reason == "turned_off":
        raise refusal(route, "turned_off", 409, MACHINE_TURNED_OFF)
    # Frozen for an operator's move to a v2 box: no owner action until the
    # move goes on or is rolled back.
    if machine.stop_reason == "migration":
        raise refusal(route, "migrating", 409, MACHINE_MIGRATING)
    if body.action == "stop":
        if machine.desired_state != "stopped":
            emit_after_commit(session, current_telemetry(), "cloud_machine_stopped", {})
            record_machine_event(session, "stopped", "owner", machine.backend)
        machines.stop(machine, "owner", now)
        if workspace.controller_id is not None:
            # A sign-in or recheck still waiting for the machine would wait
            # for a start nobody asked for: each says the machine stopped.
            await AgentControllerOperationStore().cancel_open_kinds(
                session,
                workspace.tenant_id,
                controller_id=workspace.controller_id,
                kinds=PROVIDER_SETUP_KINDS,
                error={
                    "code": "machine_stopped",
                    "message": "Switch Cloud was stopped before it got to this. "
                    "Start it and try again.",
                },
            )
    elif body.action == "start":
        if machine.desired_state == "stopped":
            emit_after_commit(
                session,
                current_telemetry(),
                "cloud_machine_started",
                {"stopped_by": machine.stop_reason or "unknown"},
            )
            record_machine_event(session, "woken", "owner", machine.backend)
        machines.start(machine, now)
        note_start_click(machine, now)
    else:
        starting_over = machine.state != "error"
        if starting_over:
            await _refuse_unless_stalled(session, machine, now)
        elif machine.error_code == BOX_MISSING and machine.backend == "box":
            # Its box is gone: the new one enrols afresh, as on Core's re-ask.
            await forget_missing_box(
                factory,
                machine,
                await workspaces_on(factory, machine.id, every_row=True),
                by="retry",
            )
            machine.heartbeat = None
            machine.heartbeat_at = None
            machine.running_observed_at = None
        machines.retry(machine, now)
        # A retry starts the box again: its clock starts now.
        note_start_click(machine, now)
        if starting_over:
            record_machine_event(session, "requested", "restarted", machine.backend)
            logger.info(
                "Cloud machine %s: its owner started its stalled start over.",
                machine.id,
                extra={
                    STRUCTURED_FIELDS: {
                        "switch": {
                            "event": "hosted.start_started_over",
                            "machine": machine.id,
                        }
                    }
                },
            )
    await session.commit()
    return {"machine": await machine_summary(session, machine, workspace)}


STILL_BEING_MADE = (
    "Your cloud box is still being made. The first start can take a few minutes."
)
WAITING_FOR_ROOM = (
    "Your cloud box is waiting for room in Switch Cloud. It starts as soon as "
    "there is room."
)


def _in_minutes(span: timedelta) -> str:
    minutes = math.ceil(span.total_seconds() / 60)
    return f"{minutes} minute{'' if minutes == 1 else 's'}"


NOT_STALLED = (
    f"Your cloud box started less than {_in_minutes(STALLED_START)} ago. "
    "Give it a moment longer."
)


async def _refuse_unless_stalled(
    session: AsyncSession, machine: CloudMachine, now: datetime
) -> None:
    """Retry on a machine not in error starts a box's stalled start over
    (`start_stalled`), as the sweep's connect timeout and the Retry after it
    would, without the wait for the timeout. Refused for anything else: a
    machine that isn't a box still starting, a start under `STALLED_START`
    old, one waiting for room (starting over gains nothing), and a box still
    being made (its request has its own expiry)."""
    if not box_starting(machine):
        raise refusal(
            "retry",
            "not_in_error",
            409,
            "Only a cloud box that is in error or slow to start can be retried."
            if machine.backend == "box"
            else "This machine isn't in error, so there is nothing to retry.",
        )
    if waiting_for_room(machine):
        raise refusal("retry", "waiting_for_room", 409, WAITING_FOR_ROOM)
    if not start_stalled(machine, now):
        raise refusal("retry", "not_stalled", 409, NOT_STALLED)
    if await provision_open(session, machine.id, now):
        raise refusal("retry", "being_made", 409, STILL_BEING_MADE)


def _started_over_just_now(machine: CloudMachine, now: datetime) -> bool:
    """A box whose start began under `STALLED_START` ago and is still on it."""
    return box_starting(machine) and not start_stalled(machine, now)

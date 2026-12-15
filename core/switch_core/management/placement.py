"""Controller state, and whether an agent may be placed on a controller.

A controller's state is read from its connection's recorded transitions
(`connection_ledger.py`) and the lease of the switch-core process holding it
(`switch_core/process_lease.py`), so every process answers alike and a restart changes
nothing:

- `revoked`: its credential is gone.
- `online`: its socket is attached, and the process holding it is alive
  (its lease renewed within `LEASE_TTL`, and not stopped). Also while it
  reattaches after that process shut down, for up to `MOVE_GRACE` after the
  stop (`reattaching`): a release moves every machine to another process,
  and a machine moving is not a machine gone.
- `offline`: it has connected before, and its socket went (closed, its
  heartbeat lapsed, taken over and not replaced, the server shut down and it
  did not reattach in time), or the process holding it died without saying
  so.
- `unknown`: no connection has ever been recorded for it: enrolled but never
  run, or connected only to a server that did not record connections.

Its status report is not what makes it online; the report carries the
details (providers, disk, agents).

Placement needs the controller online and its last status report fresh,
within three status intervals, since that report is what the provider checks
read. The interval is the one an attached controller is told
(`attached_report_within_s`): ten status intervals, since its socket already
says it is alive, except a Switch Cloud machine's, which keeps the status
interval (`report_within_s`). It refuses, with a contract reason code, when either is not so, when
the definition's provider is not installed there, or when its login is
missing or expired. A provider whose login is `unknown` passes: the
controller could not tell, and refusing would block every provider whose CLI
has no probe.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from switch_core.db.models import AgentController
from switch_core.management import reason_codes
from switch_core.management.errors import ManagementError
from switch_core.process_lease import SERVER_SHUTDOWN, ProcessLeases

if TYPE_CHECKING:
    from switch_core.db.stores.agent_controller_store import ControllerConnection

ControllerState = Literal["online", "offline", "unknown", "revoked"]

STALE_AFTER_INTERVALS = 3

# How many status intervals an attached controller may go without reporting
# when nothing in its report changed.
ATTACHED_REPORT_INTERVALS = 10

# `unconfirmed`: the device keeps a login where its check can't read it (an OS
# keychain). Placement is allowed, as for `unknown`.
PROVIDER_AUTH_STATES = frozenset({"ok", "expired", "missing", "unconfirmed", "unknown"})


def is_revoked(controller: AgentController) -> bool:
    return controller.revoked_at is not None or controller.api_key_id is None


def controller_state(
    controller: AgentController, leases: ProcessLeases
) -> ControllerState:
    if is_revoked(controller):
        return "revoked"
    if controller.connected_at is None:
        return "unknown"
    if reattaching(controller, leases):
        return "online"
    if controller.disconnected_at is not None:
        return "offline"
    if not leases.holds(controller.connection_process_id):
        return "offline"
    return "online"


def reattaching(
    controller: AgentController | ControllerConnection, leases: ProcessLeases
) -> bool:
    """Whether the controller's socket went only because the process holding
    it shut down less than `MOVE_GRACE` ago: its controller is reattaching to
    another process. A socket that went for its own reason before that is
    gone."""
    return leases.moving(controller.connection_process_id) and went_with_its_process(
        controller
    )


def went_with_its_process(controller: AgentController | ControllerConnection) -> bool:
    """Whether nothing was written of the socket going but its process
    shutting down: the row still shows it open, or closed by the server."""
    return (
        controller.disconnected_at is None
        or controller.disconnect_reason == SERVER_SHUTDOWN
    )


def attached_report_within_s(controller: AgentController, interval_seconds: int) -> int:
    """How often the controller must report while its socket is attached. A
    Switch Cloud machine keeps the status interval: its awake time is counted
    from the gaps between its reports."""
    if controller.kind == "ec2":
        return interval_seconds
    return ATTACHED_REPORT_INTERVALS * interval_seconds


def status_is_fresh(
    controller: AgentController, *, now: datetime, interval_seconds: int
) -> bool:
    """Whether the controller has reported status within three intervals."""
    if controller.status is None or controller.last_seen_at is None:
        return False
    stale_after = timedelta(seconds=STALE_AFTER_INTERVALS * interval_seconds)
    return now - controller.last_seen_at <= stale_after


def provider_auth(entry: dict[str, Any]) -> str:
    """The entry's `auth`, with any value this server does not know read as unknown."""
    auth = entry.get("auth")
    return auth if auth in PROVIDER_AUTH_STATES else "unknown"


def placement_refusal(
    controller: AgentController,
    provider: str,
    *,
    leases: ProcessLeases,
    now: datetime,
    interval_seconds: int,
    waking: bool,
    box_starting: bool = False,
) -> tuple[str, str] | None:
    """The reason code and message refusing this placement, or None to allow
    it. A `waking` controller is a Switch Cloud machine that is starting: it is
    judged by its last status report, since it is offline until it is up. On a
    `box_starting` box (a Switch Cloud box starting or coming back) a
    controller that has never reported is `machine_starting`, to retry, never
    "never connected"."""
    state = controller_state(controller, leases)
    if state == "revoked":
        return reason_codes.CONTROLLER_REVOKED, "the controller has been revoked"
    if box_starting and (state == "unknown" or controller.status is None):
        # It has never reported (a new box, or one brought back that enrols
        # afresh): nothing to judge it by until it's up. A box waking from
        # sleep is judged by its last report, as any `waking` machine is.
        return (
            reason_codes.MACHINE_STARTING,
            "the cloud box is getting ready; try again in a moment",
        )
    # A machine that is starting has no live connection to judge it by yet.
    if not (waking and controller.status is not None):
        if state == "unknown":
            return (
                reason_codes.CONTROLLER_OFFLINE,
                "the controller has never connected to Switch",
            )
        if state == "offline":
            return (
                reason_codes.CONTROLLER_OFFLINE,
                "the controller is not connected to Switch",
            )
        if not status_is_fresh(controller, now=now, interval_seconds=interval_seconds):
            return (
                reason_codes.CONTROLLER_OFFLINE,
                "the controller has not reported status recently",
            )
    assert controller.status is not None
    providers = controller.status.get("providers")
    entry = next(
        (
            item
            for item in (providers if isinstance(providers, list) else [])
            if isinstance(item, dict) and item.get("provider") == provider
        ),
        None,
    )
    if entry is None or entry.get("installed") is not True:
        return (
            reason_codes.PROVIDER_NOT_INSTALLED,
            f"{provider} is not installed on this controller",
        )
    auth = provider_auth(entry)
    if auth == "missing":
        return (
            reason_codes.PROVIDER_LOGIN_MISSING,
            f"{provider} is not logged in on this controller",
        )
    if auth == "expired":
        return (
            reason_codes.PROVIDER_LOGIN_EXPIRED,
            f"the {provider} login on this controller has expired",
        )
    return None


def require_placement(
    controller: AgentController,
    provider: str,
    *,
    leases: ProcessLeases,
    now: datetime,
    interval_seconds: int,
    waking: bool,
    box_starting: bool = False,
) -> None:
    refusal = placement_refusal(
        controller,
        provider,
        leases=leases,
        now=now,
        interval_seconds=interval_seconds,
        waking=waking,
        box_starting=box_starting,
    )
    if refusal is not None:
        code, message = refusal
        raise ManagementError(409, code, f"Cannot place the agent: {message}.")

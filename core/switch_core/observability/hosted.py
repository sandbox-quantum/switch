"""Metrics for hosted agents' cloud machines, from what their controllers
already send Core.

Every cloud machine's controller sends Core a status report, and the hosted
controller service (the reconciler) polls Core and reports what it observes.
Nothing new runs on a machine: the numbers here are read out of those.

**Only numbers and fixed words leave.** A status report carries text a
machine chose (`detail`, `directory`, provider messages) and ids (agents,
sessions). None of it is read here. Each report is reduced, as it arrives, to
a summary of bounded counts and words from the fixed sets below
(`box_summary`), and that summary is all the gauges ever see. A value outside
a set is left out or becomes `other`, never itself.

**One process reports the gauges.** Several Core processes share one
database, and each would otherwise report every machine. The sampler takes a
session-level advisory lock on a connection of its own, and only the process
holding it reports. The lock goes with the connection if the process dies,
and another process's sampler takes it on its next try.

**The summaries live on the cloud machine row** (`cloud_machines.heartbeat`,
per workspace, beside the time of the report). That table is global, so the
sampler reads every machine without binding a tenant, and nothing new is
stored beyond counts.

The series both kinds of machine can fill carry `backend`, the kind of
machine from its row: `vm` for a v1 machine (`V1_BACKEND`) and `box` for a
box (`BOX_BACKEND`). The rest (restarts, the valve, the
provider gateway and the like) only boxes report, and carry no `backend`.
Nothing here runs without `OTLP_ENDPOINT`: no registry is installed then, and
the sampler isn't started.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from switch_core.observability.catalogue import (
    CONTROLLER_CREDENTIAL_REFUSALS,
    HOSTED_AGENT_RESTARTS_10M,
    HOSTED_AGENTS,
    HOSTED_AGENTS_PER_BOX_MAX,
    HOSTED_AGENTS_STOPPED,
    HOSTED_BOX_ANON_MEMORY,
    HOSTED_BOX_CPU_USED,
    HOSTED_BOX_EVICTIONS,
    HOSTED_BOX_MEMORY_USED,
    HOSTED_BOX_REMOVALS,
    HOSTED_BOX_ROLLBACK,
    HOSTED_BOX_ROLLBACK_SECONDS,
    HOSTED_BOX_START_STEP_SECONDS,
    HOSTED_BOXES,
    HOSTED_BOXES_BY_AGENTS,
    HOSTED_BOXES_BY_IMAGE,
    HOSTED_BOXES_EXPECTED,
    HOSTED_BOXES_REPORTING,
    HOSTED_BOXES_VALVE_MEMORY,
    HOSTED_CLAIM_REFUSED,
    HOSTED_CLOUD_ERRORS,
    HOSTED_CONTROLLER_ERRORS,
    HOSTED_CONTROLLER_RESTARTS,
    HOSTED_DISK_USED,
    HOSTED_GATEWAY,
    HOSTED_MACHINE_EVENTS,
    HOSTED_OPERATOR_BOXES_LIVE,
    HOSTED_OPERATOR_CEILING,
    HOSTED_POOL_BOXES,
    HOSTED_POOL_CLAIMS,
    HOSTED_POOL_FALLBACKS,
    HOSTED_POOL_REAP_REFUSED,
    HOSTED_POOL_REFILL_SECONDS,
    HOSTED_POOL_RETIRED,
    HOSTED_POOL_SIZE,
    HOSTED_PROVIDER_LOGIN_PROBLEMS,
    HOSTED_PROVISION_SECONDS,
    HOSTED_RECONCILER_SILENCE,
    HOSTED_ROLLOUT_BLOCKED,
    HOSTED_ROLLOUT_BOXES,
    HOSTED_ROLLOUT_PRESS_HELD,
    HOSTED_ROLLOUT_RECOVERY,
    HOSTED_ROLLOUT_STAGE,
    HOSTED_ROLLOUT_TARGET,
    HOSTED_ROUTE_REFUSALS,
    HOSTED_SESSIONS,
    HOSTED_START_SECONDS,
    HOSTED_UPDATE_NOW,
    HOSTED_UPDATE_NOW_SECONDS,
    HOSTED_VALVE_PARKS,
    HOSTED_WAITING_FOR_ROOM,
    OBSERVABILITY_SAMPLE_FAILURES,
)
from switch_core.observability.metrics import GaugeReading, metrics

logger = logging.getLogger(__name__)

# The controller's `PROCESS_STATES`, and the session states a report may carry
# (`none` for an agent with no session state).
PROCESS_STATES = (
    "pending",
    "starting",
    "running",
    "stopping",
    "stopped",
    "crashed",
    "failed",
)
SESSION_STATES = ("active", "waking", "parked", "none")
STOP_REASONS = ("out_of_memory", "crash_loop", "other")
# What a box's valve can report about memory, and the provider gateway's
# counts: boxes only.
VALVE_STATES = ("unprotected", "failing")
SESSION_KINDS = ("running", "max")
GATEWAY_KINDS = ("agents", "refused")
# The providers a controller runs (`agent-providers`), and the login states a
# report can carry that mean a provider can't be used. `unknown` (the check
# could not tell) is not counted. Anything else is `other`.
PROVIDERS = (
    "claude",
    "codex",
    "opencode",
    "cursor",
    "antigravity",
    "deepseek-harness",
    "copilot",
    "droid",
    "cline",
    "junie",
    "mistral-vibe",
    "goose",
    "qwen",
    "pi",
    "muse",
    "hermes",
)
LOGIN_PROBLEMS = ("missing", "expired")
# The kinds of cloud machine (`cloud_machines.backend`): a v1 machine and a
# box. Anything else is left out of the gauges, and `other`
# on a counter.
BACKENDS = ("vm", "box")
V1_BACKEND = "vm"
BOX_BACKEND = "box"

# The controller refusal codes (`management.reason_codes`) a refused
# credential is counted by, plus the hosted controller service's own two, a
# lockout's two words and `controller_token` (a
# controller's own bearer offered on the operator API). Any other code is
# counted as `other`.
REFUSAL_REASONS = frozenset(
    {
        "missing_credential",
        "invalid_credential",
        "token_expired",
        "controller_revoked",
        "workspace_not_enabled",
        "enrollment_code_invalid",
        "missing",
        "wrong",
        "locked_out",
        "lockout_started",
        "controller_token",
        "other",
    }
)
# The kinds of route a credential is refused on, including the cloud
# controller service's provisioner and operator routes. Anything else is
# `other`.
REFUSAL_ROUTES = frozenset(
    {
        "agent",
        "management",
        "controller",
        "hosted_controller",
        "hosted_provisioner",
        "hosted_operator",
    }
)
# Cloud machine changes, each with its fixed words: the claim's change, the
# failure, what woke it, why it stopped, and `new` or `restart` for ready.
# Anything else is `other`.
MACHINE_EVENTS: dict[str, frozenset[str]] = {
    "requested": frozenset({"new", "joined_workspace", "unretained", "restarted"}),
    "ready": frozenset({"new", "restart"}),
    "failed": frozenset(
        {
            "not_scheduled",
            "never_started",
            "never_connected",
            # A machine started again (a wake or a restart) that didn't connect
            # within the timeout, apart from a first launch's `never_connected`.
            "wake_failed",
            # A machine that needs attention and has never been ready: its
            # launch was refused (the controller's own checks) or never came up.
            "launch_refused",
            # The box scaler gave up waiting for room: every machine full.
            "no_room",
            "owner_left",
            "needs_attention",
            "reported",
            # An error observed while the machine is wanted stopped, retained
            # or deleted.
            "stop_failed",
            # A v2 box the scaler found missing from the cluster after it was
            # made, that Core didn't ask for again (`box_provision.box_missing`).
            "box_missing",
        }
    ),
    # `returned`: its owner came back to an app (`POST /hosted-machines/wake`).
    # `update`: put to sleep for a box image update, woken on the new image.
    # `provider_setup`: its owner signed a provider in or checked one.
    "woken": frozenset(
        {"message", "agent_placed", "owner", "returned", "update", "provider_setup"}
    ),
    # `admin`: an operator holds it stopped (`switch-cloud-machine stop`).
    # `update`: put to sleep for a box image update (`visibility/box_updates`).
    "stopped": frozenset({"idle", "owner", "retained", "admin", "gave_up", "update"}),
}

# A report older than this counts as gone, so a silent machine's agents drop
# out of the gauges rather than being reported as they were when it went quiet.
REPORT_FRESH_SECONDS = 180
# No count from a machine is believed past this: a bigger one is clamped.
MAX_COUNT = 1_000_000

SAMPLE_INTERVAL_SECONDS = 30.0
SAMPLE_TIMEOUT_SECONDS = 5.0
FAILURE_LOG_INTERVAL_SECONDS = 60.0

# The lock the one reporting process holds. A fixed name, hashed by Postgres.
LOCK_NAME = "switch-hosted-metrics"

_FAILED_PROCESS_STATES = frozenset({"crashed", "failed"})


def _count(value: Any) -> int:
    """A count from a report: a non-negative int, clamped; anything else 0."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, min(value, MAX_COUNT))


def _optional_count(value: Any) -> int | None:
    """A count a report may leave out: None when absent or not an int."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(0, min(value, MAX_COUNT))


def _word(value: Any, allowed: tuple[str, ...], fallback: str) -> str:
    return value if isinstance(value, str) and value in allowed else fallback


def stop_reason(reason: Any) -> str:
    return _word(reason, STOP_REASONS[:2], "other")


def refusal_reason(reason: str) -> str:
    return reason if reason in REFUSAL_REASONS else "other"


def backend_of(value: Any) -> str:
    return _word(value, BACKENDS, "other")


def route_kind(path: str) -> str:
    """The kind of route a path is, from a fixed list, never the path itself,
    which the client chose."""
    if path == "/v1/management" or path.startswith("/v1/management/"):
        return "management"
    if path == "/v1/controllers" or path.startswith("/v1/controllers/"):
        return "controller"
    return "agent"


def box_summary(
    machine: Mapping[str, Any],
    agents: Any,
    providers: Any = None,
    backend: str = V1_BACKEND,
) -> dict[str, Any]:
    """A status report reduced to counts and fixed words: what the gauges read.

    `machine` is the report's `machine` object and `agents` its `agents` list,
    as stored. No id, name, path or free text is copied: each value is a
    bounded int, a bool, or a word from a fixed set. The restart, memory,
    valve and gateway figures only a box sends, so they are kept only for a
    `backend` of `box`: a v1 machine's summary is the same as without them.
    """
    by_state: dict[str, int] = {}
    stopped = dict.fromkeys(STOP_REASONS, 0)
    restarts = waiting = 0
    for agent in agents if isinstance(agents, list) else []:
        if not isinstance(agent, Mapping):
            continue
        process = _word(agent.get("process"), PROCESS_STATES, "other")
        if process == "other":
            # Core's schema takes any string; a state outside the set is not
            # counted rather than reported as text.
            continue
        session = _word(agent.get("session"), SESSION_STATES[:3], "none")
        key = f"{process}:{session}"
        by_state[key] = by_state.get(key, 0) + 1
        reason = agent.get("reason")
        if process in _FAILED_PROCESS_STATES or reason == "out_of_memory":
            stopped[stop_reason(reason)] += 1
        restarts += _count(agent.get("restarts_10m"))
        waiting_for_room = agent.get("waiting_for_room")
        if isinstance(waiting_for_room, Mapping):
            waiting += _count(waiting_for_room.get("count"))
    login_problems: dict[str, int] = {}
    for entry in providers if isinstance(providers, list) else []:
        if not isinstance(entry, Mapping) or entry.get("installed") is False:
            continue
        auth = entry.get("auth")
        if auth not in LOGIN_PROBLEMS:
            continue
        key = f"{_word(entry.get('provider'), PROVIDERS, 'other')}:{auth}"
        login_problems[key] = min(login_problems.get(key, 0) + 1, MAX_COUNT)
    summary: dict[str, Any] = {
        "agents": by_state,
        "stopped": stopped,
        "sessions_running": _count(machine.get("sessions_running")),
        "sessions_max": _count(machine.get("sessions_max")),
        "login_problems": login_problems,
    }
    if backend != BOX_BACKEND:
        return summary
    valve = machine.get("valve_memory")
    return {
        **summary,
        "restarts_10m": min(restarts, MAX_COUNT),
        "waiting_for_room": min(waiting, MAX_COUNT),
        "valve_memory": valve if valve in VALVE_STATES else None,
        "gateway_agents": _count(machine.get("gateway_agents")),
        "gateway_refused": _count(machine.get("gateway_refused")),
        "valve_parks": _optional_count(machine.get("valve_parks")),
    }


def _used_percent(total: Any, free: Any) -> float | None:
    """100 × (total − free) ÷ total, or None for figures that aren't a sane
    pair of byte counts."""
    if (
        isinstance(total, int)
        and isinstance(free, int)
        and not isinstance(total, bool)
        and not isinstance(free, bool)
        and total > 0
        and 0 <= free <= total
    ):
        return 100.0 * (total - free) / total
    return None


def record_box_report(machine: Mapping[str, Any], backend: str = V1_BACKEND) -> None:
    """How full a cloud machine's memory and disk were, recorded as its report
    arrives (once per machine: `reports_memory`), and a box's anonymous
    memory and CPU where it sends them. The machine can make all of these up
    (its owner's agents run there): they are for dashboards only, never for
    billing, limits or placement without the cluster's own figures."""
    attributes = {"backend": backend_of(backend)}
    memory = _used_percent(
        machine.get("mem_total_bytes"), machine.get("mem_free_bytes")
    )
    if memory is not None:
        metrics().observe(HOSTED_BOX_MEMORY_USED, attributes, memory)
    disk = _used_percent(
        machine.get("disk_total_bytes"), machine.get("disk_free_bytes")
    )
    if disk is not None:
        metrics().observe(HOSTED_DISK_USED, attributes, disk)
    cpu = machine.get("cpu_used_percent")
    if (
        isinstance(cpu, int | float)
        and not isinstance(cpu, bool)
        and 0 <= cpu <= 100
        and backend == BOX_BACKEND
    ):
        metrics().observe(HOSTED_BOX_CPU_USED, {}, float(cpu))
    anon = machine.get("mem_anon_bytes")
    if isinstance(anon, int) and not isinstance(anon, bool) and anon >= 0:
        metrics().observe(HOSTED_BOX_ANON_MEMORY, {}, float(anon))


def record_evictions(evictions: int | None) -> None:
    """Boxes the operator says were pushed off their machine."""
    if evictions:
        metrics().increment(HOSTED_BOX_EVICTIONS, {}, float(_count(evictions)))


# A box start's cases (the requirement's A and B; a new agent
# or a resumed session on an awake box isn't a box start) and its stages, in
# the order they happen: the one place these words are defined, so the
# dashboards and monitors that filter on them must use exactly these.
START_CASES = ("first_start", "wake")
START_STAGES = (
    "box_requested",  # the click to the box request (0 when asked for earlier)
    "box_claimed",  # to the operator claiming the request (first start)
    "box_provisioned",  # to the operator's result (first start)
    "code_issued",  # to Core giving the box its enrolment code
    "box_running",  # to the scaler seeing the box running: the pod seeing the code
    "controller_enrolled",  # to the box's controller enrolling (first start)
    "controller_reported",  # to the box's controller reporting
    "ready",  # to Core marking the box ready
    "total",  # the click to ready: the stages above, added up
    "since_box_request",  # a first start's box request to ready
    "first_reply",  # the click to the agent's first message, after ready
    "reply_after_ready",  # ready to the agent's first message, typing included
    "reply_after_message",  # the first message to the agent, or ready if later
)
# Whether a first start's box came from the warm pool: `yes`, `no` (made from
# scratch), or `none` for a wake, or a start the claim didn't record.
START_POOL = ("yes", "no", "none")


def record_start_stage(case: str, stage: str, seconds: float, from_pool: str) -> None:
    """One stage of a box start. Only the fixed words are ever recorded; a
    negative or absurd figure (a clock change) is not."""
    if case in START_CASES and stage in START_STAGES and 0 <= seconds <= 86_400:
        metrics().observe(
            HOSTED_START_SECONDS,
            {
                "case": case,
                "stage": stage,
                "from_pool": from_pool if from_pool in START_POOL else "none",
            },
            seconds,
        )


# The cluster's own steps inside a box start's `box_running` stage, in order,
# as the box scaler reads them from the box pod's status (`start_steps` on its
# observation). Each is the time from the step before.
START_STEPS = (
    "scaled_to_pod_created",  # the scaler scaling up to the pod existing
    "pod_created_to_scheduled",  # to `PodScheduled`
    "scheduled_to_initialized",  # to `Initialized` (the starter done)
    "initialized_to_started",  # to the box container running (pull and start)
    "started_to_ready",  # to `Ready`
)
MAX_STEP_SECONDS = 3600.0


def record_start_steps(case: str, steps: Mapping[str, float]) -> None:
    """A box start's cluster steps, as the scaler read them. Only the fixed
    words are recorded, and a figure outside 0 to an hour is not."""
    if case not in START_CASES:
        return
    for step in START_STEPS:
        seconds = steps.get(step)
        if isinstance(seconds, int | float) and not isinstance(seconds, bool):
            if 0 <= seconds <= MAX_STEP_SECONDS:
                metrics().observe(
                    HOSTED_BOX_START_STEP_SECONDS,
                    {"case": case, "step": step},
                    float(seconds),
                )


def record_provisioned(seconds: float, backend: str = V1_BACKEND) -> None:
    """How long a new machine took from its claim to its first status report.
    A negative or absurd figure (a clock change) is not recorded."""
    if 0 <= seconds <= 86_400:
        metrics().observe(
            HOSTED_PROVISION_SECONDS, {"backend": backend_of(backend)}, seconds
        )


CLOUD_CALLS = ("launch", "start", "stop", "terminate", "volume", "describe", "other")
CLOUD_ERROR_KINDS = ("capacity", "throttled", "permission", "other")
CONTROLLER_ERROR_KINDS = ("cloud", "core_api", "state", "other")


def record_cloud_error(
    call: str, kind: str, count: int = 1, backend: str = V1_BACKEND
) -> None:
    """Failed cloud calls the hosted controller service reported, in its fixed
    words (Core's schema has already capped the count)."""
    if count > 0:
        metrics().increment(
            HOSTED_CLOUD_ERRORS,
            {
                "call": _word(call, CLOUD_CALLS, "other"),
                "kind": _word(kind, CLOUD_ERROR_KINDS, "other"),
                "backend": backend_of(backend),
            },
            count,
        )


def record_controller_errors(counts: Mapping[Any, int]) -> None:
    """The hosted controller service's errors since it last reported, by kind
    (Core's schema has already capped each count)."""
    for kind, count in counts.items():
        if count > 0:
            metrics().increment(
                HOSTED_CONTROLLER_ERRORS,
                {"kind": _word(kind, CONTROLLER_ERROR_KINDS, "other")},
                count,
            )


def record_controller_restart(backend: str = V1_BACKEND) -> None:
    """A cloud machine's agent controller started again."""
    metrics().increment(HOSTED_CONTROLLER_RESTARTS, {"backend": backend_of(backend)})


def record_sample_failure(sampler: str) -> None:
    """One sample a background sampler couldn't take, by its fixed name. Its
    own warning never reaches Datadog (the observability package's logs are
    kept out of the export to avoid loops), so this count is what shows it."""
    metrics().increment(OBSERVABILITY_SAMPLE_FAILURES, {"sampler": sampler})


def reports_memory(
    reports: Mapping[str, Any], workspace_id: str, now: datetime
) -> bool:
    """Whether this workspace's report is the one that records the machine's
    memory: the first, by workspace id, of the machine's fresh reports. A
    machine serving several workspaces sends its memory in each report, and
    counting it once per machine keeps the p95 fair. If that workspace's
    controller goes quiet, its report goes stale and the next one takes over."""
    fresh = [
        key
        for key, report in reports.items()
        if key == workspace_id
        or (isinstance(report, Mapping) and _fresh(report.get("at"), now))
    ]
    return bool(fresh) and min(fresh) == workspace_id


def record_credential_refusal(reason: str, route: str) -> None:
    """One refused controller credential, by its fixed reason code and kind
    of route only: never the address, the path or any part of the token."""
    metrics().increment(
        CONTROLLER_CREDENTIAL_REFUSALS,
        {
            "reason": refusal_reason(reason),
            "route": route if route in REFUSAL_ROUTES else "other",
        },
    )


def machine_event_reason(event: str, reason: Any) -> str:
    return reason if reason in MACHINE_EVENTS.get(event, ()) else "other"


def record_machine_event(
    session: AsyncSession, event: str, reason: Any, backend: Any = V1_BACKEND
) -> None:
    """Count one cloud machine change once `session` commits, and never if it
    rolls back, as its product telemetry event is (`emit_after_commit`, whose
    listeners this mirrors). It counts whether or not product telemetry is
    on, and only fixed words."""
    attributes = {
        "event": event if event in MACHINE_EVENTS else "other",
        "reason": machine_event_reason(event, reason),
        "backend": backend_of(backend),
    }
    after_commit(
        session, lambda: metrics().increment(HOSTED_MACHINE_EVENTS, attributes)
    )


def after_commit(session: AsyncSession, record: Callable[[], None]) -> None:
    """Run `record` once `session` commits, and never if it rolls back, as
    product telemetry's `emit_after_commit` does."""
    sync = session.sync_session
    committed = False
    decided = False

    def on_commit(_session: Session) -> None:
        nonlocal committed
        # A savepoint's commit fires this too, with the savepoint still
        # current; only the outermost commit makes the change durable.
        if not _session.in_nested_transaction():
            committed = True

    def on_end(_session: Session, transaction: SessionTransaction) -> None:
        nonlocal decided
        # Only the outermost transaction decides; a savepoint ending doesn't.
        # The listeners stay registered, inert once decided: removing one
        # while the session dispatches its events is refused.
        if decided or transaction.parent is not None:
            return
        decided = True
        if committed:
            record()

    sa_event.listen(sync, "after_commit", on_commit)
    sa_event.listen(sync, "after_transaction_end", on_end)


class ReconcilerWatch:
    """When this process last heard from the hosted controller service: its
    machine list poll, or an observation. In memory, per process. With
    hosted agents on, the process starts the count when it starts
    (`start`), so the gauge is there from boot; the minimum over pods is how
    long the reconciler has been silent. It watches the reconciler without
    changing its process."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: float | None = None

    def heard(self) -> None:
        self._last = self._clock()

    def start(self) -> None:
        """Count silence from now, if nothing has been heard yet: a process
        that starts while the reconciler is down reports rising silence
        rather than nothing, so the alert can fire."""
        if self._last is None:
            self._last = self._clock()

    def readings(self) -> Iterator[GaugeReading]:
        last = self._last
        if last is None:
            return
        yield GaugeReading(
            HOSTED_RECONCILER_SILENCE, max(0.0, self._clock() - last), {}
        )


_reconciler = ReconcilerWatch()


def reconciler_watch() -> ReconcilerWatch:
    return _reconciler


def reconciler_heard() -> None:
    """The hosted controller service just called: its poll or an observation."""
    _reconciler.heard()


def _per_backend() -> dict[str, int]:
    return dict.fromkeys(BACKENDS, 0)


# What an owned box is doing, for `switch.hosted.boxes`, and the buckets
# `switch.hosted.boxes_by_agents` counts boxes in, by their agents.
BOX_STATES = ("in_use", "awake_idle", "asleep", "retained", "starting", "error")
AGENT_BUCKETS = ("0", "1", "2", "3-4", "5-8", "9+")


# The box operator's image update, as its claim report summarises it: the
# stages it moves boxes in (then `done` or `idle`), the states it counts moved
# boxes in, and what can hold it up. Fixed words: the report is refused
# unless it uses only these.
# A critical update counts every box it moves as `critical`; the others count
# each as `dropped` or `rest` (`canary` and `waiting_on_canaries` come only
# from an operator from before, which moved canary boxes first).
ROLLOUT_MOVING_STAGES = ("dropped", "canary", "rest", "critical")
ROLLOUT_STAGES = (*ROLLOUT_MOVING_STAGES, "done", "idle")
ROLLOUT_BOX_STATES = ("moved", "waiting_to_wake", "ready")
ROLLOUT_BLOCKED = (
    "paused",
    "stopped_box_not_ready",
    "no_boxes_asleep",
    "waiting_on_canaries",
)


@dataclass
class HostedSnapshot:
    """The gauges' values, as of one sample. The ones both kinds of machine
    fill are kept per `backend`; the rest are boxes' only. `box_counts` holds
    each fresh box's since-start count of valve parks, keyed by
    machine and workspace, for the sampler to turn into rises."""

    agents: dict[tuple[str, str, str], int] = field(default_factory=dict)
    stopped: dict[tuple[str, str], int] = field(default_factory=dict)
    sessions_running: dict[str, int] = field(default_factory=_per_backend)
    sessions_max: dict[str, int] = field(default_factory=_per_backend)
    boxes_reporting: dict[str, int] = field(default_factory=_per_backend)
    boxes_expected: dict[str, int] = field(default_factory=_per_backend)
    # The warm pool: its configured size and its boxes by state.
    pool_size: int = 0
    pool_boxes: dict[str, int] = field(default_factory=dict)
    # The box operator's last report: its live boxes and its ceiling.
    operator_boxes_live: int | None = None
    operator_ceiling: int | None = None
    # Its update rollout summary (`ROLLOUT_*`), None from an operator that
    # doesn't send one. Checked on the way in, and again when read.
    operator_rollout: Mapping[str, Any] | None = None
    login_problems: dict[tuple[str, str, str], int] = field(default_factory=dict)
    restarts_10m: int = 0
    waiting_for_room: int = 0
    valve_memory: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(VALVE_STATES, 0)
    )
    gateway_agents: int = 0
    gateway_refused: int = 0
    box_counts: dict[str, int | None] = field(default_factory=dict)
    boxes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(BOX_STATES, 0))
    boxes_by_agents: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(AGENT_BUCKETS, 0)
    )
    agents_per_box_max: int = 0
    # Owned boxes by short image digest (`short_image`), `unknown` if unreported.
    boxes_by_image: dict[str, int] = field(default_factory=dict)


#: How many distinct images the gauge names before folding the rest into
#: `other`, so a bad report can't grow its series without bound.
MAX_IMAGES = 20


def short_image(digest: object) -> str:
    """A box's image as the gauge names it: the digest's first 12 hex
    characters, or `unknown`."""
    if isinstance(digest, str) and digest.startswith("sha256:"):
        hexpart = digest[len("sha256:") :]
        if len(hexpart) == 64 and all(c in "0123456789abcdef" for c in hexpart):
            return hexpart[:12]
    return "unknown"


def agent_bucket(agents: int) -> str:
    if agents <= 2:
        return str(max(agents, 0))
    if agents <= 4:
        return "3-4"
    if agents <= 8:
        return "5-8"
    return "9+"


def box_state(row: MachineRow, sessions_running: int) -> str | None:
    """Which of `BOX_STATES` an owned box is in, or None for one being
    deleted."""
    if row.state in ("deleting", "deleted") or row.desired_state == "deleted":
        return None
    if row.state == "error":
        return "error"
    if row.state == "retained" or row.desired_state == "retained":
        return "retained"
    if row.desired_state == "stopped":
        return "asleep"
    if row.state == "ready":
        return "in_use" if sessions_running > 0 else "awake_idle"
    return "starting"


@dataclass(frozen=True)
class MachineRow:
    """What the sampler reads of one cloud machine."""

    id: str
    state: str
    desired_state: str
    heartbeat: Mapping[str, Any] | None
    heartbeat_at: datetime | None
    backend: str = V1_BACKEND
    # Which of the machine's boxes is current (`visibility/box_identity`).
    box_generation: int = 0


def _fresh(at: Any, now: datetime) -> bool:
    if isinstance(at, datetime):
        moment = at
    elif isinstance(at, str):
        try:
            moment = datetime.fromisoformat(at)
        except ValueError:
            return False
    else:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return now - moment <= timedelta(seconds=REPORT_FRESH_SECONDS)


def expected_to_run(row: MachineRow) -> bool:
    """Whether a machine should be running and reporting: the one rule behind
    `switch.hosted.boxes_expected`, so a machine meant to be quiet (stopped by
    its owner or for idleness) never reads as gone silent."""
    return row.state == "ready" and row.desired_state == "running"


def _count_box(
    snap: HostedSnapshot, row: MachineRow, reports: Mapping[Any, Any], now: datetime
) -> None:
    """One owned box into `boxes` and, by its last reports however old,
    `boxes_by_agents`: a box asleep still has its agents."""
    running = 0
    agents: int | None = None
    for report in reports.values():
        if not isinstance(report, Mapping):
            continue
        summary = report.get("metrics")
        if not isinstance(summary, Mapping):
            continue
        if _fresh(report.get("at"), now):
            running += _count(summary.get("sessions_running"))
        by_state = summary.get("agents")
        if isinstance(by_state, Mapping):
            agents = min(
                (agents or 0) + sum(_count(n) for n in by_state.values()), MAX_COUNT
            )
    state = box_state(row, running)
    if state is None:
        return
    snap.boxes[state] += 1
    facts = (row.heartbeat or {}).get("box")
    image = short_image(facts.get("image") if isinstance(facts, Mapping) else None)
    if image not in snap.boxes_by_image and len(snap.boxes_by_image) >= MAX_IMAGES:
        image = "other"
    snap.boxes_by_image[image] = snap.boxes_by_image.get(image, 0) + 1
    if agents is not None:
        snap.boxes_by_agents[agent_bucket(agents)] += 1
        snap.agents_per_box_max = max(snap.agents_per_box_max, agents)


def snapshot_of(rows: list[MachineRow], now: datetime) -> HostedSnapshot:
    """The gauges, from the machines' stored summaries."""
    snap = HostedSnapshot()
    for row in rows:
        backend = row.backend if row.backend in BACKENDS else None
        if backend is None:
            # Not a kind of machine the gauges know: left out, never mixed
            # into another kind's counts.
            continue
        if expected_to_run(row):
            snap.boxes_expected[backend] += 1
            if _fresh(row.heartbeat_at, now):
                snap.boxes_reporting[backend] += 1
        reports = (row.heartbeat or {}).get("controllers") or {}
        if not isinstance(reports, Mapping):
            reports = {}
        if backend == BOX_BACKEND:
            _count_box(snap, row, reports, now)
        for workspace_id, report in reports.items():
            if not isinstance(report, Mapping) or not _fresh(report.get("at"), now):
                continue
            summary = report.get("metrics")
            if not isinstance(summary, Mapping):
                continue
            agents = summary.get("agents")
            for key, number in agents.items() if isinstance(agents, Mapping) else []:
                process, _, session = str(key).partition(":")
                if process in PROCESS_STATES and session in SESSION_STATES:
                    key3 = (backend, process, session)
                    snap.agents[key3] = snap.agents.get(key3, 0) + _count(number)
            stopped = summary.get("stopped")
            if isinstance(stopped, Mapping):
                for reason in STOP_REASONS:
                    pair = (backend, reason)
                    snap.stopped[pair] = snap.stopped.get(pair, 0) + _count(
                        stopped.get(reason)
                    )
            snap.sessions_running[backend] += _count(summary.get("sessions_running"))
            snap.sessions_max[backend] += _count(summary.get("sessions_max"))
            problems = summary.get("login_problems")
            for key, number in (
                problems.items() if isinstance(problems, Mapping) else []
            ):
                provider, _, reason = str(key).partition(":")
                if provider in (*PROVIDERS, "other") and reason in LOGIN_PROBLEMS:
                    key3 = (backend, provider, reason)
                    snap.login_problems[key3] = snap.login_problems.get(
                        key3, 0
                    ) + _count(number)
            if backend != BOX_BACKEND:
                # The rest are boxes' only: a v1 machine reports none of them.
                continue
            snap.restarts_10m += _count(summary.get("restarts_10m"))
            snap.waiting_for_room += _count(summary.get("waiting_for_room"))
            valve = summary.get("valve_memory")
            if valve in VALVE_STATES:
                snap.valve_memory[valve] += 1
            snap.gateway_agents += _count(summary.get("gateway_agents"))
            snap.gateway_refused += _count(summary.get("gateway_refused"))
            snap.box_counts[f"{row.id}/{workspace_id}"] = _optional_count(
                summary.get("valve_parks")
            )
    return snap


def snapshot_readings(snap: HostedSnapshot) -> Iterator[GaugeReading]:
    """Every gauge, including zeros, so a series that empties reads 0."""
    for backend in BACKENDS:
        for process in PROCESS_STATES:
            for session in SESSION_STATES:
                yield GaugeReading(
                    HOSTED_AGENTS,
                    float(snap.agents.get((backend, process, session), 0)),
                    {"process": process, "session": session, "backend": backend},
                )
        for reason in STOP_REASONS:
            yield GaugeReading(
                HOSTED_AGENTS_STOPPED,
                float(snap.stopped.get((backend, reason), 0)),
                {"reason": reason, "backend": backend},
            )
        for kind, values in (
            ("running", snap.sessions_running),
            ("max", snap.sessions_max),
        ):
            yield GaugeReading(
                HOSTED_SESSIONS,
                float(values[backend]),
                {"kind": kind, "backend": backend},
            )
        yield GaugeReading(
            HOSTED_BOXES_REPORTING,
            float(snap.boxes_reporting[backend]),
            {"backend": backend},
        )
        yield GaugeReading(
            HOSTED_BOXES_EXPECTED,
            float(snap.boxes_expected[backend]),
            {"backend": backend},
        )
        for provider in (*PROVIDERS, "other"):
            for reason in LOGIN_PROBLEMS:
                yield GaugeReading(
                    HOSTED_PROVIDER_LOGIN_PROBLEMS,
                    float(snap.login_problems.get((backend, provider, reason), 0)),
                    {"provider": provider, "reason": reason, "backend": backend},
                )
    yield GaugeReading(HOSTED_POOL_SIZE, float(snap.pool_size), {})
    if snap.operator_boxes_live is not None:
        yield GaugeReading(
            HOSTED_OPERATOR_BOXES_LIVE, float(snap.operator_boxes_live), {}
        )
    if snap.operator_ceiling is not None:
        yield GaugeReading(HOSTED_OPERATOR_CEILING, float(snap.operator_ceiling), {})
    yield from rollout_readings(snap.operator_rollout)
    for state in POOL_STATES:
        yield GaugeReading(
            HOSTED_POOL_BOXES, float(snap.pool_boxes.get(state, 0)), {"state": state}
        )
    yield GaugeReading(HOSTED_AGENT_RESTARTS_10M, float(snap.restarts_10m), {})
    yield GaugeReading(HOSTED_WAITING_FOR_ROOM, float(snap.waiting_for_room), {})
    for state in VALVE_STATES:
        yield GaugeReading(
            HOSTED_BOXES_VALVE_MEMORY,
            float(snap.valve_memory.get(state, 0)),
            {"state": state},
        )
    yield GaugeReading(HOSTED_GATEWAY, float(snap.gateway_agents), {"kind": "agents"})
    yield GaugeReading(HOSTED_GATEWAY, float(snap.gateway_refused), {"kind": "refused"})
    for state in BOX_STATES:
        yield GaugeReading(HOSTED_BOXES, float(snap.boxes[state]), {"state": state})
    for bucket in AGENT_BUCKETS:
        yield GaugeReading(
            HOSTED_BOXES_BY_AGENTS,
            float(snap.boxes_by_agents[bucket]),
            {"agents": bucket},
        )
    for image, count in sorted(snap.boxes_by_image.items()):
        yield GaugeReading(HOSTED_BOXES_BY_IMAGE, float(count), {"image": image})
    yield GaugeReading(HOSTED_AGENTS_PER_BOX_MAX, float(snap.agents_per_box_max), {})


def rollout_readings(summary: object) -> Iterator[GaugeReading]:
    """The operator's update rollout gauges from its stored summary: nothing
    without one. Only the fixed words are read back, so a stored value that
    is off never reaches a tag."""
    if not isinstance(summary, Mapping):
        return
    image = summary.get("image")
    if (
        isinstance(image, str)
        and len(image) == 12
        and all(c in "0123456789abcdef" for c in image)
    ):
        yield GaugeReading(HOSTED_ROLLOUT_TARGET, 1.0, {"image": image})
    at = summary.get("stage")
    for stage in ROLLOUT_STAGES:
        yield GaugeReading(
            HOSTED_ROLLOUT_STAGE, 1.0 if stage == at else 0.0, {"stage": stage}
        )
    boxes = summary.get("boxes")
    boxes = boxes if isinstance(boxes, Mapping) else {}
    for stage in ROLLOUT_MOVING_STAGES:
        counts = boxes.get(stage)
        counts = counts if isinstance(counts, Mapping) else {}
        for state in ROLLOUT_BOX_STATES:
            yield GaugeReading(
                HOSTED_ROLLOUT_BOXES,
                float(_count(counts.get(state))),
                {"stage": stage, "state": state},
            )
    held = summary.get("press_held")
    if isinstance(held, int) and not isinstance(held, bool) and held >= 0:
        yield GaugeReading(HOSTED_ROLLOUT_PRESS_HELD, float(held), {})
    recovery = summary.get("recovery")
    if isinstance(recovery, Mapping):
        for state in ROLLOUT_RECOVERY_STATES:
            yield GaugeReading(
                HOSTED_ROLLOUT_RECOVERY,
                float(_count(recovery.get(state))),
                {"state": state},
            )
    blocked = summary.get("blocked")
    blocked = blocked if isinstance(blocked, list) else []
    for reason in ROLLOUT_BLOCKED:
        yield GaugeReading(
            HOSTED_ROLLOUT_BLOCKED,
            1.0 if reason in blocked else 0.0,
            {"reason": reason},
        )


def _rise(previous: int | None, current: int | None) -> int:
    """How much a since-start count rose. The first sight is a baseline, and a
    fall is a controller restart, so the new count is all new."""
    if current is None or previous is None:
        return 0
    return current - previous if current >= previous else current


_MACHINES = text(
    "SELECT id, state, desired_state, heartbeat, heartbeat_at, backend, "
    "box_generation FROM cloud_machines WHERE state <> 'deleted'"
)
_POOL = text("SELECT state, count(*) AS boxes FROM hosted_pool_boxes GROUP BY state")
_OPERATOR = text(
    "SELECT boxes_live, box_ceiling, rollout FROM hosted_operator_reports LIMIT 1"
)
_TRY_LOCK = text("SELECT pg_try_advisory_lock(hashtext(:name))")


class HostedSampler:
    """Reads cloud machines' stored summaries on a timer, in the one process
    holding the hosted metrics lock, and reports them.

    The gauges are read from the last sample, and absent once a sample has
    failed or the lock is not held here, so a process that isn't reporting
    never sends a stale or duplicate copy.
    """

    def __init__(
        self,
        engine_factory: Callable[[], AsyncEngine],
        *,
        interval_seconds: float = SAMPLE_INTERVAL_SECONDS,
        timeout_seconds: float = SAMPLE_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        pool_size: int = 0,
    ) -> None:
        self._engine_factory = engine_factory
        self._pool_size = pool_size
        self._pool_boxes: dict[str, int] = {}
        self._operator: tuple[int | None, int | None] = (None, None)
        self._operator_rollout: Mapping[str, Any] | None = None
        self._interval = interval_seconds
        self._timeout = timeout_seconds
        self._clock = clock
        self._engine: AsyncEngine | None = None
        self._conn: AsyncConnection | None = None
        self._holds_lock = False
        self._latest: HostedSnapshot | None = None
        self._last_counts: dict[str, int | None] = {}
        self._last_failure_log = float("-inf")
        self.disabled = False

    @property
    def reporting(self) -> bool:
        return self._latest is not None

    def readings(self) -> Iterator[GaugeReading]:
        latest = self._latest
        if latest is None:
            return
        yield from snapshot_readings(latest)

    async def run_forever(self) -> None:
        try:
            while not self.disabled:
                await self.sample_once()
                await asyncio.sleep(self._interval)
        finally:
            await self.aclose()

    async def sample_once(self) -> HostedSnapshot | None:
        """Take one sample if this process holds the lock. None otherwise."""
        if self.disabled or not self._postgres():
            return None
        try:
            rows = await asyncio.wait_for(self._read(), self._timeout)
        except Exception as exc:
            self._lost()
            await self._drop_connection()
            record_sample_failure("hosted")
            self._log_failure(exc)
            return None
        if rows is None:
            self._lost()
            return None
        snap = snapshot_of(rows, self._clock())
        snap.pool_size = self._pool_size
        snap.pool_boxes = dict(self._pool_boxes)
        snap.operator_boxes_live, snap.operator_ceiling = self._operator
        snap.operator_rollout = self._operator_rollout
        self._record_rises(snap.box_counts)
        self._latest = snap
        return snap

    def _lost(self) -> None:
        """Not reporting: no gauges, and no baselines kept for the rises,
        since another process may be counting them meanwhile."""
        self._latest = None
        self._last_counts = {}

    def _record_rises(self, counts: dict[str, int | None]) -> None:
        parks = 0
        for key, parked in counts.items():
            parks += _rise(self._last_counts.get(key), parked)
        # A box that went silent is forgotten, so its return is a new baseline.
        self._last_counts = counts
        if parks:
            metrics().increment(HOSTED_VALVE_PARKS, {}, float(parks))

    def _postgres(self) -> bool:
        if self._engine is None:
            self._engine = self._engine_factory()
        if self._engine.dialect.name == "postgresql":
            return True
        logger.info("The database is not Postgres, so switch.hosted.* is not reported.")
        self.disabled = True
        return False

    async def _read(self) -> list[MachineRow] | None:
        conn = await self._connection()
        if not self._holds_lock:
            got = (await conn.execute(_TRY_LOCK, {"name": LOCK_NAME})).scalar()
            if not got:
                return None
            self._holds_lock = True
            logger.info("This process now reports the hosted machines' gauges.")
        pool = await conn.execute(_POOL)
        self._pool_boxes = {str(row.state): int(row.boxes) for row in pool}
        operator = (await conn.execute(_OPERATOR)).first()
        self._operator = (
            (None, None) if operator is None else (operator[0], operator[1])
        )
        rollout = None if operator is None else operator[2]
        self._operator_rollout = rollout if isinstance(rollout, Mapping) else None
        result = await conn.execute(_MACHINES)
        return [
            MachineRow(
                id=str(row.id),
                state=str(row.state),
                desired_state=str(row.desired_state),
                heartbeat=row.heartbeat if isinstance(row.heartbeat, Mapping) else None,
                heartbeat_at=row.heartbeat_at,
                backend=str(row.backend),
                box_generation=int(row.box_generation),
            )
            for row in result
        ]

    async def _connection(self) -> AsyncConnection:
        if self._conn is None:
            assert self._engine is not None
            conn = await self._engine.connect()
            # Autocommit: the lock is held by the session, and the sampler
            # never sits idle in a transaction.
            self._conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            self._holds_lock = False
        return self._conn

    def _log_failure(self, exc: BaseException) -> None:
        now = time.monotonic()
        if now - self._last_failure_log < FAILURE_LOG_INTERVAL_SECONDS:
            return
        self._last_failure_log = now
        logger.warning(
            "Could not read the cloud machines for their metrics (%s); retrying "
            "every %.0fs, and saying so at most once a minute.",
            type(exc).__name__,
            self._interval,
        )

    async def _drop_connection(self) -> None:
        conn, self._conn = self._conn, None
        # Closing the connection releases its session lock.
        self._holds_lock = False
        if conn is None:
            return
        try:
            await asyncio.wait_for(conn.close(), self._timeout)
        except Exception:
            logger.debug("Closing the hosted metrics sampler's connection failed.")

    async def aclose(self) -> None:
        self._lost()
        await self._drop_connection()
        engine, self._engine = self._engine, None
        if engine is not None:
            await engine.dispose()


# Why a cloud machine claim was refused at a limit: fixed words only.
CLAIM_REFUSALS = ("workspace_full", "person_full")


POOL_PATHS = ("pool", "fallback")
POOL_STATES = ("requested", "waiting", "retiring")
POOL_RETIRED = ("image", "age", "size", "make_failed", "failed_claim")


def record_pool_claim(session: AsyncSession, path: str) -> None:
    """Count one new box with the warm pool on, by `path`, once `session`
    commits. Only a fixed word, never who."""
    if path not in POOL_PATHS:
        return
    after_commit(
        session, lambda: metrics().increment(HOSTED_POOL_CLAIMS, {"path": path})
    )


# Why a new box wasn't a warm pool box, so it was made from scratch (or, on
# a full server, refused): the pool pick's checks in order, then `revived`
# (the person's cleaned-up row was brought back, which never takes a pool
# box) and `pool_off` (a pool is set, but this server can't take from it).
POOL_FALLBACKS = (
    "no_key",
    "operator_unseen",
    "operator_cannot_bind",
    "not_allowed",
    "blocked",
    "no_box",
    "claim_lost",
    "retried_move_name",
    "revived",
    "pool_off",
)


def record_pool_fallback(session: AsyncSession, reason: str) -> None:
    """A new box that didn't get a warm pool box, by a fixed `reason`: logged
    and counted once `session` commits, never who."""
    word = reason if reason in POOL_FALLBACKS else "other"

    def record() -> None:
        logger.warning("A new box got no warm pool box (%s).", word)
        metrics().increment(HOSTED_POOL_FALLBACKS, {"reason": word})

    after_commit(session, record)


def record_pool_retired(session: AsyncSession, reason: str) -> None:
    """Count one pool box retired, by a fixed `reason`, once `session`
    commits (`failed_before_owner` reads as `failed_claim`)."""
    word = "failed_claim" if reason == "failed_before_owner" else reason
    if word not in POOL_RETIRED:
        return
    after_commit(
        session, lambda: metrics().increment(HOSTED_POOL_RETIRED, {"reason": word})
    )


def record_pool_refill_seconds(session: AsyncSession, seconds: float) -> None:
    """Time one pool box from Core asking to the operator reporting it made,
    once `session` commits."""
    if seconds < 0:
        return
    after_commit(
        session, lambda: metrics().observe(HOSTED_POOL_REFILL_SECONDS, {}, seconds)
    )


def record_pool_reap_refused() -> None:
    """Count one reaper report Core refused, at once (the refusal commits
    nothing)."""
    metrics().increment(HOSTED_POOL_REAP_REFUSED, {})


REMOVAL_OUTCOMES = ("claimed", "removed", "refused", "unjustified")


def record_box_removal(outcome: str, count: int = 1) -> None:
    """Count box removals by a fixed `outcome`, at once. Never which box."""
    if outcome not in REMOVAL_OUTCOMES or count <= 0:
        return
    metrics().increment(HOSTED_BOX_REMOVALS, {"outcome": outcome}, float(count))


UPDATE_NOW_RESULTS = (
    "accepted",
    "downgraded",
    "changed",
    "not_owner",
    "not_available",
    "in_progress",
    "target_changed",
    "limit",
    "daily_limit",
    "busy",
    "waiting_for_slot",
    "done",
    "failed",
)
#: Why an update failed, as `box_update_now.ERRORS` names it; `none` for any
#: other result.
UPDATE_NOW_REASONS = (
    "not_available",
    "stopped",
    "update_failed",
    "start_failed",
    "rollback_failed",
    "stayed_busy",
    "newer_testing",
    "move_unconfirmed",
    "none",
)


def record_update_now(result: str, reason: str) -> None:
    """Count one press of Update, or one update's end, by a fixed `result`
    and, for `failed`, a fixed `reason` (otherwise `none`), at once. Never
    which box or who."""
    if result not in UPDATE_NOW_RESULTS:
        return
    metrics().increment(
        HOSTED_UPDATE_NOW,
        {
            "result": result,
            "reason": reason if reason in UPDATE_NOW_REASONS else "none",
        },
    )


#: The rollout's recovery states, as its claim report counts them.
ROLLOUT_RECOVERY_STATES = (
    "stuck",
    "rolled_back",
    "rollback_failed",
    "left_for_a_person",
    "waiting_for_room",
)
BOX_ROLLBACK_EVENTS = frozenset(
    {"stuck", "rolled_back", "rollback_failed", "no_room_retry"}
)


def record_box_rollback(session: AsyncSession, event: str) -> None:
    """Count one rollback event (`BOX_ROLLBACK_EVENTS`) once `session` commits."""
    if event not in BOX_ROLLBACK_EVENTS:
        return
    after_commit(
        session, lambda: metrics().increment(HOSTED_BOX_ROLLBACK, {"event": event})
    )


def record_box_rollback_seconds(session: AsyncSession, seconds: float) -> None:
    """Time one stuck box's recovery, once `session` commits."""
    if seconds < 0:
        return
    after_commit(
        session, lambda: metrics().observe(HOSTED_BOX_ROLLBACK_SECONDS, {}, seconds)
    )


def record_update_now_seconds(seconds: float) -> None:
    """Time one update from its press to the box running the new image."""
    if seconds < 0:
        return
    metrics().observe(HOSTED_UPDATE_NOW_SECONDS, {}, seconds)


def record_claim_refused(reason: str) -> None:
    """Count one claim refused at a limit (`switch.hosted.claim_refused`), at
    once: a refusal commits nothing. Only a fixed word, never who."""
    if reason not in CLAIM_REFUSALS:
        return
    metrics().increment(HOSTED_CLAIM_REFUSED, {"reason": reason})


# The hosted box routes whose refusals are counted, and why each was refused:
# fixed words chosen by the branch that refused, never read from a message.
REFUSED_ROUTES = (
    "ensure",
    "start",
    "stop",
    "retry",
    "observation",
    "prepare",
    "provisioner_result",
    "provisioner_step",
    "removal_gone",
    "pool_gone",
    "update",
)
ROUTE_REFUSALS = (
    "revision_mismatch",
    "retained",
    "deleted",
    "paused",
    "turned_off",
    "admin_stopped",
    "migrating",
    "not_in_error",
    # Retry on a box still starting (`hosted_machines._refuse_unless_stalled`).
    "not_stalled",
    "waiting_for_room",
    "being_made",
    "unavailable",
    "conflict",
    "not_found",
    "not_bound",
    "owner_left",
    "enrollment_unavailable",
    "stale_claim",
    "person_boxes_full",
    # A press of Update on a cloud device (`box_update_now`).
    "not_owner",
    "not_available",
    "in_progress",
    "target_changed",
    "limit",
    "daily_limit",
    "busy",
    "other",
)


def record_route_refusal(route: str, reason: str) -> None:
    """One refused request on a hosted box route. A word outside the sets is
    counted as `other`, never itself."""
    metrics().increment(
        HOSTED_ROUTE_REFUSALS,
        {
            "route": route if route in REFUSED_ROUTES else "other",
            "reason": reason if reason in ROUTE_REFUSALS else "other",
        },
    )

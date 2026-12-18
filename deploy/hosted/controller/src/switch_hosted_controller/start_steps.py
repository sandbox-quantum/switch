"""A box start's own steps in the cluster, read from the box pod's status.

When the box scaler sees a box it watched start come up, it sends Core how
long each step took (`start_steps` on the observation): the scaler scaling
the StatefulSet up to the pod existing, then to the pod scheduled, to its
init containers done (the starter), to the box container running (the image
pull and the container start), and to the pod ready. Core counts them as
`switch.hosted.box_start_step_seconds`.

Only durations leave, in seconds: never the pod's name, node, image or any
message. A step whose two ends aren't both known is left out, never guessed:
the scaler's own scale time lives in memory, so after a scaler restart the
first step is missing. Kubernetes keeps these times to the second, so a step
can read up to a second short or long.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

# In order. Core declares the same words (`observability.hosted.START_STEPS`)
# and refuses any other.
STEPS = (
    "scaled_to_pod_created",
    "pod_created_to_scheduled",
    "scheduled_to_initialized",
    "initialized_to_started",
    "started_to_ready",
)
# Core refuses a step over an hour; one that long isn't a start worth timing.
MAX_STEP_S = 3600.0
# The pod's times are whole seconds and the scale time isn't: a step this far
# below 0 is that rounding, and counts as 0.
ROUNDING_S = 1.0
# The box's main container: `agents` in the split template, `box` in the older single one.
BOX_CONTAINERS = ("agents", "box")
BOX_POD = "box-0"


def _at(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.timestamp()


def _condition(status: Mapping[str, Any], kind: str) -> float | None:
    for condition in status.get("conditions") or []:
        if (
            isinstance(condition, Mapping)
            and condition.get("type") == kind
            and condition.get("status") == "True"
        ):
            return _at(condition.get("lastTransitionTime"))
    return None


def _container_started(status: Mapping[str, Any]) -> float | None:
    statuses = {
        c.get("name"): c for c in status.get("containerStatuses") or [] if isinstance(c, Mapping)
    }
    for name in BOX_CONTAINERS:
        if name in statuses:
            running = (statuses[name].get("state") or {}).get("running")
            return _at(running.get("startedAt")) if isinstance(running, Mapping) else None
    return None


def pod_steps(pod: Mapping[str, Any], scaled_at: float | None) -> dict[str, float]:
    """Each step's seconds, from the pod as the API returned it and the time
    the scaler scaled the box up (None when it didn't, in this process)."""
    status = pod.get("status") if isinstance(pod.get("status"), Mapping) else {}
    metadata = pod.get("metadata") if isinstance(pod.get("metadata"), Mapping) else {}
    assert isinstance(status, Mapping) and isinstance(metadata, Mapping)
    points = (
        scaled_at,
        _at(metadata.get("creationTimestamp")),
        _condition(status, "PodScheduled"),
        _condition(status, "Initialized"),
        _container_started(status),
        _condition(status, "Ready"),
    )
    out: dict[str, float] = {}
    for step, start, end in zip(STEPS, points, points[1:], strict=False):
        if start is None or end is None:
            continue
        seconds = end - start
        if -ROUNDING_S < seconds < 0:
            seconds = 0.0
        if 0 <= seconds <= MAX_STEP_S:
            out[step] = round(seconds, 1)
    return out


def box_pod(pods: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for pod in pods:
        if (pod.get("metadata") or {}).get("name") == BOX_POD:
            return pod
    return None


class StartStepWatch:
    """Which boxes the scaler watched start, and when it scaled each up, so a
    box's steps are sent once, with the observation that first reports it
    running. A box it never saw starting (a warm pool box already running
    when it was given to its person) sends none: nothing started."""

    def __init__(self, wall: Callable[[], float] = time.time):
        self._wall = wall
        self._starting: dict[str, float | None] = {}

    def scaled(self, machine_id: str) -> None:
        self._starting[machine_id] = self._wall()

    def starting(self, machine_id: str) -> None:
        self._starting.setdefault(machine_id, None)

    def forget(self, machine_id: str) -> None:
        self._starting.pop(machine_id, None)

    def take(
        self,
        machine_id: str,
        pods: Callable[[], Sequence[Mapping[str, Any]] | None],
    ) -> dict[str, float] | None:
        """The steps of a box that just came up, once; None for a box not
        watched starting, or with no pod to read. `pods` is only called for a
        box watched starting, so no other box's pod is read."""
        if machine_id not in self._starting:
            return None
        scaled_at = self._starting.pop(machine_id)
        pod = box_pod(pods() or [])
        if pod is None:
            return None
        return pod_steps(pod, scaled_at) or None

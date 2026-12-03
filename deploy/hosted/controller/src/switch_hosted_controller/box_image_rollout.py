"""The box operator's update pass: moving asleep boxes to the target image.

A box is only ever moved while it's asleep (its `box` StatefulSet at 0 replicas, read again just before the patch,
so a wake in between is never raced), through `BoxImageKubeApi.update_image`, the one write the cluster lets the
operator make to an existing box. Order: a box whose image has dropped off `allowed_images` first, then the canary
boxes, then 10% of the rest, then everything. A batch only starts once every box moved in the batches before it has
come ready after its next wake; a box that doesn't within `ready_within_s` stops the rollout (an alert) until the
target changes. `paused` stops it at the next pass.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .box_image_update import BoxChanged

logger = logging.getLogger(__name__)

DEFAULT_READY_WITHIN_S = 15 * 60.0
STAGES = ("dropped", "canary", "tenth", "rest")


class RolloutKube(Protocol):
    def statefulset(
        self, namespace: str
    ) -> dict | None: ...  # the box's `box` StatefulSet, None if gone
    def update_image(
        self, namespace: str, image: str, sts: dict | None = None
    ) -> Any: ...  # BoxChanged if `sts` is out of date


@dataclass
class RolloutSettings:
    image: str
    allowed: frozenset[str]
    canary: frozenset[str] = frozenset()  # box namespaces to move first
    paused: bool = False
    ready_within_s: float = DEFAULT_READY_WITHIN_S


@dataclass
class Moved:
    namespace: str
    stage: str
    at: float
    ready: bool = False
    woke_at: float | None = None  # first seen awake after the move
    came_ready: bool = False  # woken and ready on the new image (not just slept past the wait)


@dataclass
class Rollout:
    """What the operator remembers across passes, for one target image (reset when the target changes)."""

    image: str = ""
    moved: dict[str, Moved] = field(default_factory=dict)
    stopped: str | None = None  # the box that failed to come ready, once stopped
    stalled_alerted: bool = False
    blocked_since: float | None = None  # a stage with boxes left, none of which could be moved
    # What the last pass found, for `rollout_summary` (not saved): the stage it's at (`STAGES`, `done` or `idle`;
    # None before a pass has got that far) and what held it up, if anything (`no_boxes_asleep`,
    # `waiting_on_canaries`).
    stage: str | None = None
    blocked: str | None = None


def _images(sts: dict) -> list[Any]:
    spec = ((sts.get("spec") or {}).get("template") or {}).get("spec") or {}
    return [
        c.get("image") for group in ("initContainers", "containers") for c in spec.get(group) or []
    ]


def _asleep(sts: dict) -> bool:
    return (sts.get("spec") or {}).get("replicas") == 0


def _ready(sts: dict) -> bool:
    status = sts.get("status") or {}
    return (sts.get("spec") or {}).get("replicas", 0) >= 1 and status.get("readyReplicas", 0) >= 1


def _stage_of(namespace: str, images: list[Any], settings: RolloutSettings) -> str:
    if any(image != settings.image and image not in settings.allowed for image in images):
        return "dropped"
    if namespace in settings.canary:
        return "canary"
    return "later"


def _canary_unproven(state: Rollout, settings: RolloutSettings, current: dict[str, dict]) -> bool:
    """With canary boxes configured (and present), none of them has yet run the new image: woken and ready on it,
    whether this rollout moved it or it was already there (an operator that lost its progress)."""
    present = [ns for ns in settings.canary if ns in current]
    if not present:
        return False
    if any(m.came_ready for m in state.moved.values() if m.namespace in settings.canary):
        return False
    return not any(
        _ready(current[ns]) and all(image == settings.image for image in _images(current[ns]))
        for ns in present
    )


def rollout_pass(
    kube: RolloutKube,
    boxes: Iterable[str],
    settings: RolloutSettings,
    state: Rollout,
    now: float,
) -> Rollout:
    """One pass over the live boxes. Returns the state to keep."""
    if state.image != settings.image:
        state = Rollout(image=settings.image)
    if settings.paused:
        logger.info("Box image rollout paused.")
        return state
    if state.stopped is not None:
        return state
    namespaces = sorted(set(boxes))
    current: dict[str, dict] = {}
    for namespace in namespaces:
        sts = kube.statefulset(namespace)
        if sts is not None:
            current[namespace] = sts
    # How the boxes already moved are doing: ready after their wake, or too slow.
    for moved in state.moved.values():
        sts = current.get(moved.namespace)
        if moved.ready:
            # Done by sleeping past the wait: it still proves the image once it wakes ready.
            if not moved.came_ready and sts is not None and _ready(sts):
                moved.came_ready = True
            continue
        if sts is None:
            moved.ready = True  # gone (removed): nothing to wait for
            continue
        if _ready(sts):
            moved.ready = True
            moved.came_ready = True
            continue
        if _asleep(sts):
            # Still asleep: if the patch applied (its template has the target image) and it has slept past the
            # wait, it counts as done, so a box nobody wakes never holds the rollout up. It's checked on its
            # next wake like any box.
            if now - moved.at > settings.ready_within_s and all(
                image == settings.image for image in _images(sts)
            ):
                moved.ready = True
            moved.woke_at = None
            continue
        if moved.woke_at is None:
            moved.woke_at = now
        if now - moved.woke_at > settings.ready_within_s:
            state.stopped = moved.namespace
            logger.error(
                "Box operator ALERT: a box didn't come ready on its new image; rollout stopped: namespace=%s",
                moved.namespace,
            )
            return state
    waiting = [m for m in state.moved.values() if not m.ready]
    state.blocked = None
    at: str | None = None

    pending = {
        ns: sts
        for ns, sts in current.items()
        if any(image != settings.image for image in _images(sts))
    }
    stages: dict[str, list[str]] = {s: [] for s in STAGES}
    later: list[str] = []
    for ns, sts in pending.items():
        stage = _stage_of(ns, _images(sts), settings)
        (later if stage == "later" else stages[stage]).append(ns)
    # The 10% batch is taken once; after it, everything left is the last batch.
    tenth_done = any(m.stage == "tenth" for m in state.moved.values())
    tenth = 0 if tenth_done or not later else math.ceil(len(later) * 0.1)
    stages["tenth"], stages["rest"] = later[:tenth], later[tenth:]
    for stage in STAGES:
        # Dropped images move at once; each later stage waits for every earlier move to come ready.
        if stage != "dropped" and waiting:
            at = max((m.stage for m in waiting), key=STAGES.index)
            break
        if stage in ("tenth", "rest") and _canary_unproven(state, settings, current):
            # The canary must actually run the new image once before anyone else gets it: a canary that only
            # slept past the wait proves nothing.
            if stages["tenth"] or stages["rest"]:
                at, state.blocked = "canary", "waiting_on_canaries"
            break
        moved_now = 0
        for ns in stages[stage]:
            sts = kube.statefulset(ns)  # again, just before the write
            if sts is None or not _asleep(sts):
                continue
            try:
                # At the version just read (replicas 0): a wake since then
                # makes the API server refuse it, and the box waits a pass.
                kube.update_image(ns, settings.image, sts)
            except BoxChanged:
                logger.info("Box changed before its image update; next pass: namespace=%s", ns)
                continue
            state.moved[ns] = Moved(ns, stage, now)
            moved_now += 1
            logger.info("Box moved to the target image: namespace=%s stage=%s", ns, stage)
        if stages[stage]:
            at = stage
            state.blocked = None if moved_now else "no_boxes_asleep"
        if stage != "dropped" and stages[stage]:
            # One stage per pass, then wait for it. A stage whose boxes are all awake (a canary that never
            # sleeps) can't move: say so once it has held the rollout up for a while.
            if moved_now:
                state.blocked_since = None
            elif state.blocked_since is None:
                state.blocked_since = now
            elif (
                not state.stalled_alerted
                and now - state.blocked_since > 2 * settings.ready_within_s
            ):
                state.stalled_alerted = True
                logger.error(
                    "Box operator ALERT: the box image rollout stage is stalled: stage=%s boxes=%d, none asleep",
                    stage,
                    len(stages[stage]),
                )
            break
    state.stage = at or ("done" if current else "idle")
    return state


# The rollout's stage words as the metrics name them (`switch.hosted.rollout_stage` in Core).
SUMMARY_STAGES = {"dropped": "dropped", "canary": "canary", "tenth": "ten_percent", "rest": "rest"}


def short_digest(image: str) -> str | None:
    """An image's digest as the metrics name it: its first 12 hex characters, never the registry or repository."""
    _, sep, hexpart = image.rpartition("@sha256:")
    if sep and len(hexpart) == 64 and all(c in "0123456789abcdef" for c in hexpart):
        return hexpart[:12]
    return None


def rollout_summary(state: Rollout, paused: bool) -> dict[str, Any]:
    """The rollout as the operator reports it to Core with each claim, for its metrics: the target's short digest,
    the stage it's at, each moving stage's boxes (moved, of those not yet woken, of those woken ready on the new image)
    and what's holding it up. Only fixed words, a short digest and counts: never a box, a person or a namespace."""
    stage = state.stage
    if stage is None:
        # No pass has got that far (paused or stopped since the operator started): the latest batch moved, if any.
        latest = max((m.stage for m in state.moved.values()), key=STAGES.index, default=None)
        stage = latest or "idle"
    boxes = {
        word: {"moved": 0, "waiting_to_wake": 0, "ready": 0} for word in SUMMARY_STAGES.values()
    }
    for m in state.moved.values():
        counts = boxes[SUMMARY_STAGES[m.stage]]
        counts["moved"] += 1
        if m.came_ready:
            counts["ready"] += 1
        elif m.woke_at is None:
            counts["waiting_to_wake"] += 1
    blocked = []
    if paused:
        blocked.append("paused")
    if state.stopped is not None:
        blocked.append("stopped_box_not_ready")
    if state.blocked is not None and not paused and state.stopped is None:
        blocked.append(state.blocked)
    return {
        "image": short_digest(state.image),
        "stage": SUMMARY_STAGES.get(stage, stage),
        "boxes": boxes,
        "blocked": blocked,
    }

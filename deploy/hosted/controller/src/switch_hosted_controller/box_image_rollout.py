"""The box operator's update pass: moving asleep boxes to the target image.

A box is only ever moved while it's asleep (its `box` StatefulSet at 0 replicas, read again just before the patch,
so a wake in between is never raced), through `BoxImageKubeApi.update_image`, the one write the cluster lets the
operator make to an existing box.

How it moves depends on the update's urgency:

- `low` and `high`: a box whose image has dropped off `allowed_images` first, then the canary boxes, then everyone
  else. A batch only starts once every box moved in the batches before it has come ready after its next wake.
- `critical`: no batches. Every asleep box that isn't on the target yet moves on each pass, canaries or not, without
  waiting for the boxes moved before it, so a box that went quiet fast never waits behind a stage.

Whatever the urgency, a moved box that doesn't come ready within `ready_within_s` of its wake stops the rollout (an
alert) until the target changes, and `paused` stops it at the next pass.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .box_image_update import BoxChanged

logger = logging.getLogger(__name__)

DEFAULT_READY_WITHIN_S = 15 * 60.0
STAGES = ("dropped", "canary", "rest", "critical")
URGENCIES = ("critical", "high", "low")
# A stage the operator once had, as kept in a saved rollout from before: what it stands for now.
OLD_STAGES = {"tenth": "rest"}
# Boxes the list shows awake that a pass still reads by name, as possibly just gone to sleep (`_rechecked`): those
# Core may have put to sleep for the update since the list began. At most this many a pass, taken in turn.
RECHECK_MAX = 500


class RolloutKube(Protocol):
    def statefulset(
        self, namespace: str
    ) -> dict | None: ...  # the box's `box` StatefulSet, None if gone
    def update_image(
        self, namespace: str, image: str, sts: dict | None = None
    ) -> Any: ...  # BoxChanged if `sts` is out of date

    # Optional: every box's StatefulSet by namespace in one read, or None to read box by box (`box_listing`).
    # def statefulsets(self) -> dict[str, dict] | None: ...


@dataclass
class RolloutSettings:
    image: str
    allowed: frozenset[str]
    canary: frozenset[str] = frozenset()  # box namespaces to move first
    paused: bool = False
    ready_within_s: float = DEFAULT_READY_WITHIN_S
    urgency: str = (
        "low"  # `URGENCIES`: `critical` moves every asleep box at once, the others go in batches
    )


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
    # The boxes the last pass would have moved had they been asleep (not saved): Core only puts those to sleep for
    # the update, so a box waiting its turn isn't stopped and woken again on its old image.
    movable: frozenset[str] = frozenset()
    # Whether the last pass that completed found the canaries proven on this target (never with none configured), and
    # the rollout neither paused nor stopped (not saved): only then does the operator move a box at its owner's press
    # (`update`). Not saved: a restarted operator's first pass, run before its first claim, finds it again (saving
    # it would change the saved progress's shape, which an older operator refuses whole).
    canaries_passed: bool = False
    # Since when canaries are configured but none has proven this target, and whether that's been raised (not saved:
    # a restarted operator counts again from its start, so an alert may come later, never falsely).
    canaries_unproven_since: float | None = None
    canaries_alerted: bool = False
    # Boxes a press moved back because they didn't start on this target: known-bad for it, so the rollout leaves them
    # on their old image (never moved to it again, never watched, never a reason to stop) until the target changes.
    # Saved beside the progress, in a key of its own an older operator never reads (`box_operator.PRESS_HELD_DATA`).
    press_held: set[str] = field(default_factory=set)
    recheck_from: int = 0  # where the next pass's turn of `_rechecked` starts (not saved)


#: How long canaries may be configured with none proving the target before the operator pages: a canary box deleted
#: or never woken leaves every owner's Update unavailable (it is offered only once a canary proves the target), and
#: a day is longer than any canary owner normally goes without a message, so it never pages for a slow one.
CANARY_ALERT_S = 24 * 3600.0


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
    was_movable = state.movable
    state.movable = frozenset()
    # `canaries_passed` is set only by an outcome this pass reaches: a read that fails part-way leaves it as the
    # last complete pass found it, so one flaky read never closes owners' presses.
    if settings.paused:
        logger.info("Box image rollout paused.")
        state.canaries_passed = False
        return state
    if state.stopped is not None:
        state.canaries_passed = False
        return state
    namespaces = sorted(set(boxes) - state.press_held)
    for held in state.press_held:
        state.moved.pop(held, None)
    current: dict[str, dict] = {}
    # Every box at once where the client can (one LIST, `box_listing`); box by box otherwise, as before. Either way
    # each write below reads its box again by name first.
    listing = getattr(kube, "statefulsets", None)
    listed = listing() if listing is not None else None
    by_name: set[str] = set()
    for namespace in namespaces:
        sts = listed.get(namespace) if listed is not None else None
        if sts is None:  # not listed: no LIST this pass, or a box made since it
            sts = kube.statefulset(namespace)
            by_name.add(namespace)
        if sts is not None:
            current[namespace] = sts
    # From the list, which a box Core put to sleep for the update since it began still shows awake: those (the boxes
    # the last pass would have moved) are read by name before the move, a bounded number a pass. Any other box the
    # list shows awake isn't read at all.
    skip_awake: set[str] = set()
    if listed is not None:
        awake = sorted(ns for ns, sts in current.items() if ns not in by_name and not _asleep(sts))
        recheck = _rechecked(awake, was_movable, state)
        skip_awake = set(awake) - recheck
    # A box moved and not yet ready may have woken since the list began: read by name (a bounded number a pass), so
    # a stage waiting on it goes on as soon as it's ready, not a list later.
    if listed is not None:
        waking = sorted(
            m.namespace
            for m in state.moved.values()
            if not m.ready and m.namespace in current and m.namespace not in by_name
        )[:RECHECK_MAX]
        for namespace in waking:
            fresh = kube.statefulset(namespace)
            by_name.add(namespace)
            if fresh is None:
                current.pop(namespace, None)
            else:
                current[namespace] = fresh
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
            state.canaries_passed = False
            logger.error(
                "Box operator ALERT: a box didn't come ready on its new image; rollout stopped: namespace=%s",
                moved.namespace,
            )
            return state
    # Only a canary that has run the target proves it: with none configured (or none present) nothing is proven, so
    # an owner's press is never taken even though the rollout itself goes ahead.
    state.canaries_passed = any(ns in current for ns in settings.canary) and not _canary_unproven(
        state, settings, current
    )
    _watch_canaries(state, settings, now, sum(ns in current for ns in settings.canary))
    waiting = [m for m in state.moved.values() if not m.ready]
    state.blocked = None
    at: str | None = None

    pending = {
        ns: sts
        for ns, sts in current.items()
        if any(image != settings.image for image in _images(sts))
    }
    if settings.urgency == "critical":
        state.movable = frozenset(pending)
        state.stage = _critical_pass(
            kube,
            [ns for ns in sorted(pending) if ns not in skip_awake],
            len(pending),
            settings,
            state,
            now,
        ) or ("done" if current else "idle")
        return state
    stages: dict[str, list[str]] = {s: [] for s in STAGES}
    for ns, sts in pending.items():
        stage = _stage_of(ns, _images(sts), settings)
        stages["rest" if stage == "later" else stage].append(ns)
    movable = set(stages["dropped"])
    for stage in ("dropped", "canary", "rest"):
        # Dropped images move at once; each later stage waits for every earlier move to come ready.
        if stage != "dropped" and waiting:
            at = max((m.stage for m in waiting), key=STAGES.index)
            break
        if stage == "rest" and _canary_unproven(state, settings, current):
            # The canary must actually run the new image once before anyone else gets it: a canary that only
            # slept past the wait proves nothing.
            if stages["rest"]:
                at, state.blocked = "canary", "waiting_on_canaries"
            break
        movable.update(stages[stage])
        moved_now = _move_asleep(
            kube, [ns for ns in stages[stage] if ns not in skip_awake], stage, settings, state, now
        )
        if stages[stage]:
            at = stage
            state.blocked = None if moved_now else "no_boxes_asleep"
        if stage != "dropped" and stages[stage]:
            # One stage per pass, then wait for it.
            _note_stall(state, stage, len(stages[stage]), moved_now, settings, now)
            break
    state.movable = frozenset(movable)
    state.stage = at or ("done" if current else "idle")
    return state


def _watch_canaries(state: Rollout, settings: RolloutSettings, now: float, present: int) -> None:
    """Page, once, when canaries are configured and none has proven the target for `CANARY_ALERT_S`."""
    if state.canaries_passed or not settings.canary:
        state.canaries_unproven_since = None
        state.canaries_alerted = False
        return
    if state.canaries_unproven_since is None:
        state.canaries_unproven_since = now
    if not state.canaries_alerted and now - state.canaries_unproven_since > CANARY_ALERT_S:
        state.canaries_alerted = True
        logger.error(
            "Box operator ALERT: no canary box has proven the update target for a day, so owners can't update their "
            "cloud devices: canaries present=%d of %d",
            present,
            len(settings.canary),
        )


def note_moved_back(state: Rollout, namespace: str) -> None:
    """A box Core moved back to its previous image because it didn't start on the target after its owner's press.

    The automatic rollout goes on: one press failing, perhaps for the cluster's own reasons (no room, a slow pull),
    says too little about the image to stop every other box's update. It is raised to the team instead (this ALERT
    line pages, and Core raises its own alert for the box), and the rollout's own watch of the boxes it moves still
    stops it if the image doesn't come ready for them. A press's box is never in that watch: it isn't the rollout's
    move. (A rollout with a failure threshold, as `max(3, 2%)` failed wakes, would count this as one.)"""
    state.moved.pop(namespace, None)
    state.press_held.add(namespace)
    logger.error(
        "Box operator ALERT: a box didn't start on its new image at its owner's press and was moved back: "
        "namespace=%s",
        namespace,
    )


def _critical_pass(
    kube: RolloutKube,
    candidates: list[str],
    pending: int,
    settings: RolloutSettings,
    state: Rollout,
    now: float,
) -> str | None:
    """A critical update: every pending box that's asleep moves now, canaries or not, whatever the boxes moved before
    it are doing (`candidates`: those of the `pending` that may be asleep). The stage it's at, or None with nothing
    left to move."""
    if not pending:
        return None
    moved_now = _move_asleep(kube, candidates, "critical", settings, state, now)
    state.blocked = None if moved_now else "no_boxes_asleep"
    _note_stall(state, "critical", pending, moved_now, settings, now)
    return "critical"


def _rechecked(awake: list[str], was_movable: frozenset[str], state: Rollout) -> set[str]:
    """Of the boxes the list shows awake, those to read by name all the same: the ones the last pass would have moved,
    which Core puts to sleep for the update, so one that went to sleep since the list began moves on this pass. At
    most `RECHECK_MAX`, taken in turn across passes."""
    candidates = [ns for ns in awake if ns in was_movable]
    if len(candidates) <= RECHECK_MAX:
        return set(candidates)
    start = state.recheck_from % len(candidates)
    turn = (candidates[start:] + candidates[:start])[:RECHECK_MAX]
    state.recheck_from = start + RECHECK_MAX
    return set(turn)


def _move_asleep(
    kube: RolloutKube,
    namespaces: list[str],
    stage: str,
    settings: RolloutSettings,
    state: Rollout,
    now: float,
) -> int:
    """Move each of `namespaces` that is asleep to the target image. How many moved."""
    moved_now = 0
    for ns in namespaces:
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
    return moved_now


def kept_moves(state: Rollout) -> list[Moved]:
    """The moved boxes the saved progress names: those not yet ready, and the canaries (one that only slept past the
    wait still proves the image on its next wake). A box already ready changes nothing once the operator restarts:
    it's on the target image, so it's never moved again."""
    return [m for m in state.moved.values() if not m.ready or m.stage == "canary"]


def _note_stall(
    state: Rollout, stage: str, boxes: int, moved_now: int, settings: RolloutSettings, now: float
) -> None:
    """A stage whose boxes are all awake (a canary that never sleeps) can't move: say so once it has held the
    rollout up for a while."""
    if moved_now:
        state.blocked_since = None
    elif state.blocked_since is None:
        state.blocked_since = now
    elif not state.stalled_alerted and now - state.blocked_since > 2 * settings.ready_within_s:
        state.stalled_alerted = True
        logger.error(
            "Box operator ALERT: the box image rollout stage is stalled: stage=%s boxes=%d, none asleep",
            stage,
            boxes,
        )


# The rollout's stage words as the metrics name them (`switch.hosted.rollout_stage` in Core).
SUMMARY_STAGES = {"dropped": "dropped", "canary": "canary", "rest": "rest", "critical": "critical"}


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
    if not boxes["critical"]["moved"]:
        del boxes[
            "critical"
        ]  # only a critical update has it, so a Core from before never sees it otherwise
    return {
        "image": short_digest(state.image),
        "stage": SUMMARY_STAGES.get(stage, stage),
        "boxes": boxes,
        "blocked": blocked,
    }


def summary_for_older_core(summary: dict[str, Any]) -> dict[str, Any]:
    """The summary in the words a Core from before the `critical` stage takes: a critical update's boxes counted
    as `rest`, as is its stage."""
    boxes = {word: dict(counts) for word, counts in summary["boxes"].items() if word != "critical"}
    critical = summary["boxes"].get("critical")
    if critical is not None:
        rest = boxes.setdefault("rest", {"moved": 0, "waiting_to_wake": 0, "ready": 0})
        for key, value in critical.items():
            rest[key] = rest.get(key, 0) + value
    stage = "rest" if summary["stage"] == "critical" else summary["stage"]
    return {**summary, "stage": stage, "boxes": boxes}

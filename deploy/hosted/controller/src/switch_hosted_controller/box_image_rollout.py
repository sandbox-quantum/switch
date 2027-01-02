"""The box operator's update pass: moving asleep boxes to the target image.

A box is only ever moved while it's asleep (its `box` StatefulSet at 0 replicas, read again just before the patch,
so a wake in between is never raced), through `BoxImageKubeApi.update_image`, the one write the cluster lets the
operator make to an existing box.

How it moves depends on the update's urgency:

- `low` and `high`: every asleep box that isn't on the target yet moves on each pass, from publication, under the
  speed limit (`max_moves_per_pass`): boxes on an image `allowed_images` has dropped first, then the rest. There are
  no canary boxes and no gate: each box moves at its next quiet moment.
- `critical`: every asleep box that isn't on the target yet moves on each pass, with no cap (in chunks, with claims
  in between). A box behind on an earlier critical update is moved that way under a `low` or `high` target too.

Whatever the urgency, every wake of a box on the target image is checked from the live boxes, whether this rollout
moved it or not and however long it slept first (`_check_wakes`). A wake is proven once the box has been ready for
`soak_s` without a break and Core, where it says (`Health`), has its controllers connected on the image with no
container restart. One that doesn't come ready within `ready_within_s` of its wake (or isn't proven by `soak_s` after
that), or goes back to sleep after `ASLEEP_FAILURE_AFTER_S` awake without coming ready, fails. Failed wakes count
towards the stop threshold (`stop_after_failures` failed wakes, or `stop_failure_share` of the wakes
checked if more), and so does a box Core moved back after its owner's press didn't start on the target. A stop (an alert) holds until the target changes or `rollout.resume` is given a new word.
`paused` stops it at the next pass.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .box_image_update import BoxChanged

logger = logging.getLogger(__name__)

DEFAULT_READY_WITHIN_S = 15 * 60.0
# A box on the target that is seen awake this long without coming ready and then goes back to sleep (Core stops a box
# whose start failed) fails its wake; one asleep again sooner is checked at its next wake.
ASLEEP_FAILURE_AFTER_S = 3 * 60.0
# A box ready on the target this long without a break (or that Core says is healthy) ran the new image: if it fails
# after that, it isn't moved back automatically (its disk may have been changed). A crash loop that only flashes
# ready never ran it.
RAN_ON_TARGET_AFTER_S = 30.0
# A box ready on the target must stay ready this long, without a break, before its wake counts as proven.
DEFAULT_SOAK_S = 5 * 60.0
# The rollout stops once this many wakes have failed, or this share of the wakes checked if that is more.
DEFAULT_STOP_AFTER_FAILURES = 3
DEFAULT_STOP_FAILURE_SHARE = 0.02
# The stop ALERT names at most this many of the boxes whose failed wakes counted (namespaces only).
MAX_NAMED_FAILURES = 20
DEFAULT_MAX_MOVES_PER_PASS = 150
DEFAULT_MAX_ROLLBACKS_PER_PASS = 50
# A critical update moves its boxes in chunks this size, with no cap on the total: the operator claims between
# chunks so new boxes aren't held up.
CRITICAL_CHUNK = 150
# The earlier targets the rollout remembers, with their urgency.
MAX_HISTORY = 20
# The order boxes are moved in within a pass, under the speed limit (after boxes Core put to sleep for the update).
MOVE_ORDER = ("dropped", "rest", "critical")


def _move_rank(stage: str) -> int:
    """A stage's place in `MOVE_ORDER`; one it doesn't name goes last."""
    return MOVE_ORDER.index(stage) if stage in MOVE_ORDER else len(MOVE_ORDER)


# Core's word on the boxes' health (`Health`) is used for this long after it was given; older, the pass goes on the
# StatefulSet's readiness and the soak alone.
HEALTH_FRESH_S = 5 * 60.0
STAGES = ("dropped", "rest", "critical")
URGENCIES = ("critical", "high", "low")
# A stage the operator once had, as kept in a saved rollout from before: what it stands for now (the canaries it once
# moved first are gone: a box moved as one is just one of the rest).
OLD_STAGES = {"tenth": "rest", "canary": "rest"}
# Boxes a pass reads by name although the list gave them (`_rechecked`, and moved boxes still waking): the list may be
# a pass old, and these may have changed since. At most this many a pass, taken in turn.
RECHECK_MAX = 500


class PassFailed(Exception):
    """No box's StatefulSet could be read this pass: nothing is decided, and the last pass's `movable` stands."""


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
    paused: bool = False
    ready_within_s: float = DEFAULT_READY_WITHIN_S
    urgency: str = "low"  # `URGENCIES`: `critical` moves with no cap
    soak_s: float = DEFAULT_SOAK_S  # ready this long without a break proves a wake
    stop_after_failures: int = DEFAULT_STOP_AFTER_FAILURES
    stop_failure_share: float = DEFAULT_STOP_FAILURE_SHARE
    # A word that, when it changes, lifts a stop (`rollout.resume`); None: nothing to lift.
    resume: str | None = None
    # The most boxes moved in one pass: a speed limit, so a pass (and the claims waiting on it) stays short when
    # a new target reaches a large fleet. Boxes on a dropped image go first.
    max_moves_per_pass: int = DEFAULT_MAX_MOVES_PER_PASS
    # The most stuck boxes moved back in one pass (`_roll_back`).
    max_rollbacks_per_pass: int = DEFAULT_MAX_ROLLBACKS_PER_PASS
    # Called once before a pass's first move write, so each box's image before its move (`Rollout.previous`) is
    # saved before the box leaves it. None: nothing to call.
    before_moves: Callable[[Rollout], None] | None = None


@dataclass(frozen=True)
class Health:
    """What Core said of the boxes the operator asked about (`asked`), at `at`: which run the target image with
    their controllers connected since their last start and no container restart since (`healthy`), and which Core
    knows but aren't (`not_healthy`). A box in neither is one Core can't say for (no machine of its own yet)."""

    asked: frozenset[str]
    healthy: frozenset[str]
    not_healthy: frozenset[str]
    at: float
    # Of those asked, the boxes Core knows ran well just before their move (`ran_before`: it stopped them for the
    # update while they were healthy) and those it knows never came up before this start (`never_ran`), when Core
    # says (`says_ran_before`). A failure of one that never ran doesn't count; one Core can't say for counts.
    ran_before: frozenset[str] = frozenset()
    says_ran_before: bool = False
    # Of those asked, each box's owner by keyed id, where Core knows it: at most one failed wake per owner counts.
    owners: dict[str, str] = field(default_factory=dict)
    never_ran: frozenset[str] = frozenset()
    # Of those asked, the boxes the cluster had no room to start: a capacity problem, never a failed wake. Whether
    # Core says (`says_no_room`): a box it no longer names isn't waiting for room any longer.
    no_room: frozenset[str] = frozenset()
    says_no_room: bool = False


@dataclass
class Moved:
    namespace: str
    stage: str
    at: float
    ready: bool = False
    woke_at: float | None = None  # first seen awake after the move
    came_ready: bool = False  # woken and ready on the new image (not just slept past the wait)


@dataclass
class Check:
    """A wake of a box on the target image, being checked: when a pass first and last saw it awake, and whether it
    has been ready since."""

    awake_since: float
    last_awake: float
    was_ready: bool = False
    ready_since: float | None = None  # ready, without a break, since
    # Whether the box ran well before this wake, as Core said: None until it has.
    ran_before: bool | None = None
    # Its owner's keyed id, as Core said: None until it has.
    owner: str | None = None
    # Core said it wasn't healthy (its controller not connected, a restart) while it was being checked.
    core_unhealthy: bool = False


@dataclass
class Rollout:
    """What the operator remembers across passes, for one target image (reset when the target changes)."""

    image: str = ""
    moved: dict[str, Moved] = field(default_factory=dict)
    stopped: str | None = None  # the box that failed to come ready, once stopped
    # Why it stopped: `failures` (the threshold was reached), or `canary` in progress saved while canaries were used.
    stop_reason: str | None = None
    # How many times this rollout has been held (stopped or paused) and gone on again, told to Core: each one starts
    # every box's turn and notice again, whether or not Core saw the hold. `held`: the last pass found it held.
    generation: int = 0
    held: bool = False
    # This target's urgency, and the earlier targets with theirs, oldest first (at most `MAX_HISTORY`): a box behind
    # on any critical one is handled as critical for this target.
    urgency: str = "low"
    history: list[tuple[str, str]] = field(default_factory=list)
    resumed: str | None = None  # the last `rollout.resume` word acted on
    stalled_alerted: bool = False
    blocked_since: float | None = None  # a stage with boxes left, none of which could be moved
    # The wakes checked on the target image (`_check_wakes`): how many have had a verdict, how many failed, the boxes
    # that failed (each counted once).
    checked: int = 0
    failures: int = 0
    failed: set[str] = field(default_factory=set)
    # The wakes being checked, and the boxes proven in their current wake (not checked again until they sleep).
    checks: dict[str, Check] = field(default_factory=dict)
    proven: set[str] = field(default_factory=set)
    # Boxes that failed but never ran well before (a full disk, a broken setup, no room): in `failed`, never
    # counted, and kept across a resume so they can't stop the rollout again and again.
    uncounted: set[str] = field(default_factory=set)
    # The boxes whose failed wake counted since the rollout started or last resumed: the stop ALERT names these.
    counted: set[str] = field(default_factory=set)
    # The owners (keyed ids) whose failed wake counted, so one owner's boxes count once.
    counted_owners: set[str] = field(default_factory=set)
    # Boxes seen awake and ready on an older image this rollout: they ran well before their move.
    seen_well: set[str] = field(default_factory=set)
    # Since when Core has refused the operator's movable boxes, and whether that has paged (kept here so restarts
    # don't reset the clock).
    movable_refused_since: float | None = None
    movable_refused_alerted: bool = False
    # This operator's first pass has run: boxes awake and ready then were checked by the one before it.
    baseline_done: bool = False
    # The boxes to ask Core about after this pass (not saved): those whose wake is being checked.
    ask: frozenset[str] = frozenset()
    # Critical boxes asleep that the last pass left for the chunks right after it (not saved: the next pass finds
    # them again).
    backlog: list[str] = field(default_factory=list)
    # How many boxes the last pass found behind on a critical update, still to move (not saved): while any are, the
    # operator passes every few seconds.
    critical_left: int = 0
    # Those boxes (not saved): named first when the movable list is cut for Core.
    critical_movable: frozenset[str] = frozenset()
    # The movable boxes the last pass found awake (not saved): asleep now, Core most likely put them to sleep.
    awake_movable: frozenset[str] = frozenset()
    # What the last pass found, for `rollout_summary` (not saved): the stage it's at (`STAGES`, `done` or `idle`;
    # None before a pass has got that far) and what held it up, if anything (`no_boxes_asleep`).
    stage: str | None = None
    blocked: str | None = None
    # The boxes the last pass would have moved had they been asleep (not saved): Core only puts those to sleep for
    # the update, so a box waiting its turn isn't stopped and woken again on its old image.
    movable: frozenset[str] = frozenset()
    # Whether the last pass that completed was on this target, with the rollout neither paused nor stopped (not
    # saved): only then does the operator move a box at its owner's press (`update`), so from publication on. Not
    # saved: a restarted operator's first pass, run before its first claim, finds it again.
    update_open: bool = False
    # Boxes a press moved back because they didn't start on this target: known-bad for it, so the rollout leaves them
    # on their old image (never moved to it again, never watched) until the target changes. Each counted once towards
    # the stop (`note_moved_back`).
    # Saved beside the progress, in a key of its own an older operator never reads (`box_operator.PRESS_HELD_DATA`).
    press_held: set[str] = field(default_factory=set)
    # Boxes their owner had moved to this target (an `update` action): Core watches those starts, so the rollout's
    # own check of wakes leaves them out. One Core moves back counts towards the stop (`note_moved_back`).
    pressed: set[str] = field(default_factory=set)
    # The automatic rollback (`_roll_back`), all for this target: each moved box's image before its move, kept
    # until its wake on the target is proven; the boxes seen ready on the target (a box that came ready there
    # before failing isn't moved back: the new image may have changed its disk); boxes stuck on the target (never
    # came ready there) still to move back; boxes moved back (never moved to this target again, a resume
    # included, until the target changes), and those still to come ready on the old image (`rollback_watch`:
    # when first seen awake there); boxes moved back that didn't come ready there either; and boxes stuck but
    # left for a person (came ready first, or nothing allowed to go back to).
    previous: dict[str, str] = field(default_factory=dict)
    ready_on_target: set[str] = field(default_factory=set)
    stuck: set[str] = field(default_factory=set)
    rolled_back: set[str] = field(default_factory=set)
    rollback_watch: dict[str, float | None] = field(default_factory=dict)
    rollback_failed: set[str] = field(default_factory=set)
    left_for_a_person: set[str] = field(default_factory=set)
    # Boxes this rollout moved that the cluster has no room to start, as Core says: while any are, nothing more
    # moves (the capacity pause), and their failures neither count nor move them back. Core retries them.
    capacity: set[str] = field(default_factory=set)
    # What's been said once for this target (`capacity`, `rolled_back`, `rollback_failed`), saved so a restart
    # doesn't page again.
    said: set[str] = field(default_factory=set)
    recheck_from: int = 0  # where the next pass's turn of `_rechecked` starts (not saved)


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


def _stage_of(images: list[Any], settings: RolloutSettings) -> str:
    if any(image != settings.image and image not in settings.allowed for image in images):
        return "dropped"
    return "rest"


def _behind_on_critical(images: list[Any], history: list[tuple[str, str]]) -> bool:
    """Whether a box on `images` hasn't received a critical update among the earlier targets (`history`, oldest
    first): one after the latest target it runs, or any if it runs none the history knows."""
    on = max((i for i, (image, _) in enumerate(history) if image in images), default=-1)
    return any(urgency == "critical" for _, urgency in history[on + 1 :])


def _on(sts: dict, image: str) -> bool:
    return all(found == image for found in _images(sts))


def _core_says(ns: str, health: Health | None, now: float) -> str:
    """Core's word on one box: `healthy`, `not_healthy`, `pending` (Core answers, but wasn't asked about it yet) or
    `unknown` (no fresh answer from Core, or a box it can't say for)."""
    if health is None or now - health.at > HEALTH_FRESH_S:
        return "unknown"
    if ns not in health.asked:
        return "pending"
    if ns in health.healthy:
        return "healthy"
    if ns in health.not_healthy:
        return "not_healthy"
    return "unknown"


def _check_wakes(
    current: dict[str, dict],
    unreadable: set[str],
    settings: RolloutSettings,
    state: Rollout,
    now: float,
    health: Health | None,
) -> str | None:
    """Every wake of a box on the target image is checked, whether this rollout moved it, it was moved before the
    operator restarted, or it was made on the target. It's proven once it has been ready for `soak_s` without a
    break and Core, where it says, has it healthy (`Health`): ready containers alone can be a crash loop between
    restarts. A readiness that breaks starts the soak again. It fails if it isn't ready within `ready_within_s` of
    the wake (a pass seeing it awake), or isn't proven by `soak_s` after that. One that goes back to sleep after
    `ASLEEP_FAILURE_AFTER_S` awake without coming ready, or ready but last said unhealthy by Core, fails too (Core
    stopped it as failed); one asleep sooner is checked again at its next wake. Each box fails at most once per target. The box that stops the rollout, or
    None."""
    first = not state.baseline_done
    state.baseline_done = True
    # The first box whose failure reaches the stop threshold. Every box is still checked this pass (each failed
    # box queued for its rollback, each proof and pause kept), not only those up to it.
    stops: str | None = None
    for ns in list(state.checks):
        if ns not in current and ns not in unreadable:
            del state.checks[ns]  # gone
    for ns, sts in current.items():
        if not _on(sts, settings.image):
            state.checks.pop(ns, None)
            state.proven.discard(ns)
            if _ready(sts):
                state.seen_well.add(ns)
            continue
        if ns in state.failed or ns in state.pressed:
            state.checks.pop(ns, None)
            continue
        if health is not None and now - health.at <= HEALTH_FRESH_S and ns in health.asked:
            if ns in health.no_room:
                state.capacity.add(ns)
            elif health.says_no_room:
                # Core no longer names it: it gave up its retries (and warned), or nothing is starting the box any
                # longer (asleep). Waiting for room no longer, so it no longer holds the pause; checked at its next
                # wake. Core counts a pending retry as no room yet, so a retry clearing the error isn't this.
                state.capacity.discard(ns)
        # The pause for a box also ends once it's ready (or gone, below).
        if _ready(sts):
            state.capacity.discard(ns)
        if _asleep(sts):
            state.proven.discard(ns)
            check = state.checks.pop(ns, None)
            if (
                check is not None
                and (not check.was_ready or check.core_unhealthy)
                and check.last_awake - check.awake_since >= ASLEEP_FAILURE_AFTER_S
            ):
                if _fail(ns, "back asleep without coming ready", check, settings, state):
                    stops = stops or ns
            continue
        if ns in state.proven:
            continue
        check = state.checks.get(ns)
        if check is None:
            moved = state.moved.get(ns)
            if first and _ready(sts) and (moved is None or moved.came_ready):
                # Awake and ready when this operator started, and not a box this rollout moved still to prove: checked
                # by the operator before, or never this rollout's to count.
                state.proven.add(ns)
                continue
            check = state.checks[ns] = Check(awake_since=now, last_awake=now)
        check.last_awake = now
        if (
            health is not None
            and health.says_ran_before
            and now - health.at <= HEALTH_FRESH_S
            and ns in health.asked
        ):
            if ns in health.ran_before:
                check.ran_before = True
            elif ns in health.never_ran and check.ran_before is None:
                check.ran_before = False
        if health is not None and now - health.at <= HEALTH_FRESH_S and ns in health.owners:
            check.owner = health.owners[ns]
        says = _core_says(ns, health, now)
        if says == "not_healthy":
            check.core_unhealthy = True
        elif says == "healthy":
            check.core_unhealthy = False
        soaking = False
        if _ready(sts):
            check.was_ready = True
            if check.ready_since is None:
                check.ready_since = now
            if says == "healthy" or now - check.ready_since >= RAN_ON_TARGET_AFTER_S:
                # It ran the new image (Core saw its controller connected, or it stayed ready a while), so the
                # image may have written to its disk: not moved back automatically if it fails from here.
                state.ready_on_target.add(ns)
            soaked = now - check.ready_since >= settings.soak_s
            if soaked and says in ("healthy", "unknown"):
                _prove(ns, state)
                continue
            soaking = says != "not_healthy"
        else:
            check.ready_since = None  # a break: the soak starts again
        awake_for = now - check.awake_since
        if (awake_for > settings.ready_within_s and not soaking) or (
            awake_for > settings.ready_within_s + settings.soak_s
        ):
            why = "not healthy within the wait" if check.was_ready else "not ready within the wait"
            if _fail(ns, why, check, settings, state):
                stops = stops or ns
    for ns in list(state.capacity):
        if ns not in current and ns not in unreadable:
            state.capacity.discard(ns)  # gone
    # Asked about: the wakes being checked, and the boxes waiting for room (asleep between Core's retries too).
    state.ask = frozenset(state.checks) | frozenset(state.capacity)
    return stops


def _prove(ns: str, state: Rollout) -> None:
    state.checks.pop(ns, None)
    state.proven.add(ns)
    state.previous.pop(ns, None)  # proven on the target: never moved back
    state.checked += 1
    moved = state.moved.get(ns)
    if moved is not None:
        moved.ready = moved.came_ready = True


def _fail(ns: str, why: str, check: Check, settings: RolloutSettings, state: Rollout) -> bool:
    """Counts a failed wake. Whether it stops the rollout: once the failures reach
    `stop_after_failures`, or `stop_failure_share` of the wakes checked if that is more (one slow box among
    thousands isn't a bad image). Only a box that ran well before its move counts (Core said so, or a pass saw it
    ready on an older image, or Core doesn't say): one already broken (a full disk, a broken setup) fails without
    counting. And at most one box per owner counts (Core names each box's owner by keyed id), so one person can't
    stop the rollout by failing their own boxes.

    A box the cluster had no room for (`Rollout.capacity`) hasn't failed: it's checked again at its next wake, which
    Core retries. Any other failed box is stuck: moved back automatically if it never came ready on the target
    (`Rollout.stuck`), else left for a person (`Rollout.left_for_a_person`)."""
    state.checks.pop(ns, None)
    if ns in state.capacity:
        logger.info("Box waiting for room isn't counted as a failed wake: namespace=%s", ns)
        return False
    state.failed.add(ns)
    if ns in state.ready_on_target:
        state.left_for_a_person.add(ns)
        logger.warning(
            "Box stuck on the target image after coming ready there; not moved back automatically (the new image"
            " may have changed its disk): namespace=%s",
            ns,
        )
    else:
        state.stuck.add(ns)
    moved = state.moved.get(ns)
    if moved is not None:
        moved.ready = True  # no longer waited for
    if check.ran_before is False and ns not in state.seen_well:
        state.uncounted.add(ns)
        logger.warning(
            "Box didn't come ready on the target image (%s), not counted: it hasn't run well before: namespace=%s",
            why,
            ns,
        )
        return False
    if check.owner is not None and check.owner in state.counted_owners:
        state.uncounted.add(ns)
        logger.warning(
            "Box didn't come ready on the target image (%s), not counted: a box of the same owner's already"
            " counted: namespace=%s",
            why,
            ns,
        )
        return False
    if check.owner is not None:
        state.counted_owners.add(check.owner)
    state.counted.add(ns)
    state.checked += 1
    state.failures += 1
    logger.warning(
        "Box didn't come ready on the target image (%s): namespace=%s failures=%d checked=%d",
        why,
        ns,
        state.failures,
        state.checked,
    )
    needed = max(
        settings.stop_after_failures, math.ceil(settings.stop_failure_share * state.checked)
    )
    if state.failures >= needed:
        state.stop_reason = "failures"
        return True
    return False


def rollout_pass(
    kube: RolloutKube,
    boxes: Iterable[str],
    settings: RolloutSettings,
    state: Rollout,
    now: float,
    health: Health | None = None,
) -> Rollout:
    """One pass over the live boxes, with Core's word on their health when it gives one (`Health`; None from a Core
    from before, and the StatefulSets' readiness and the soak decide alone). Returns the state to keep."""
    if state.image != settings.image:
        history = [entry for entry in state.history if entry[0] != settings.image]
        if state.image and state.image != settings.image:
            history = [entry for entry in history if entry[0] != state.image]
            history.append((state.image, state.urgency))
        state = Rollout(
            image=settings.image,
            resumed=state.resumed,
            movable_refused_since=state.movable_refused_since,
            movable_refused_alerted=state.movable_refused_alerted,
            history=history[-MAX_HISTORY:],
        )
    state.urgency = settings.urgency
    if settings.resume is not None and settings.resume != state.resumed:
        state.resumed = settings.resume
        if state.stopped is not None:
            logger.warning(
                "Box image rollout resumed by rollout.resume: it had stopped on namespace=%s (%s) after %d failed"
                " wake(s) of %d checked; the counts start again.",
                state.stopped,
                state.stop_reason,
                state.failures,
                state.checked,
            )
            state.stopped = state.stop_reason = None
            state.failures = state.checked = 0
            state.counted_owners.clear()
            state.counted.clear()
            # Boxes that failed stay failed for this target: not counted again, so they can't stop it again.
    held_now = settings.paused or state.stopped is not None
    if state.held and not held_now:
        state.generation += 1
        logger.info("Box image rollout goes on after a hold: generation=%d", state.generation)
    state.held = held_now
    state.critical_left = 0
    if settings.paused or state.stopped is not None:
        # Held: nothing moves forward, nothing is asked of Core for the wakes, and owners' presses wait.
        state.movable = frozenset()
        state.ask = frozenset()
        state.backlog = []
        state.update_open = False
        if settings.paused:
            # Paused: hands off, stuck boxes included.
            logger.info("Box image rollout paused.")
            return state
    stopped_before = state.stopped is not None
    namespaces = sorted(set(boxes) - state.press_held)
    for held in state.press_held:
        state.moved.pop(held, None)
    current: dict[str, dict] = {}
    unreadable: set[str] = set()
    last_error = ""
    was_movable = state.movable
    # Every box at once where the client can (one LIST, `box_listing`); box by box otherwise, as before. Either way
    # each write below reads its box again by name first.
    listing = getattr(kube, "statefulsets", None)
    listed = listing() if listing is not None else None
    by_name: set[str] = set()
    for namespace in namespaces:
        sts = listed.get(namespace) if listed is not None else None
        if sts is None:  # not listed: no LIST this pass, or a box made since it
            last_error = _read_by_name(kube, namespace, current, unreadable) or last_error
            by_name.add(namespace)
        else:
            current[namespace] = sts
    if listed is not None:
        # The list may be a pass old. Read by name again, a bounded number a pass: the boxes the last pass would have
        # moved that the list shows awake (Core puts those to sleep for the update, so one asleep since moves on this
        # pass), and the moved boxes and wakes still being watched (so a wake is judged as soon as it's ready, not a
        # list later).
        awake = sorted(ns for ns, sts in current.items() if ns not in by_name and not _asleep(sts))
        watched = sorted(
            {m.namespace for m in state.moved.values() if not m.ready} | set(state.checks)
        )
        # Two budgets of `RECHECK_MAX`, so a long watch list never crowds out a box Core just put to sleep.
        watching = [ns for ns in watched if ns in current and ns not in by_name][:RECHECK_MAX]
        again = _rechecked(awake, was_movable, state) | set(watching)
        for namespace in sorted(again):
            current.pop(namespace, None)
            last_error = _read_by_name(kube, namespace, current, unreadable) or last_error
            by_name.add(namespace)
    if unreadable:
        if len(unreadable) == len(namespaces):
            raise PassFailed(last_error)
        logger.warning(
            "Box image update pass couldn't read %d box(es) (%s); they wait for the next pass.",
            len(unreadable),
            last_error,
        )
    # The boxes moved, for the summary and the stage: woken yet, or slept past the wait (so a box nobody wakes never
    # holds the stage up). Whether a wake went well is `_check_wakes`', from the live boxes alone.
    for moved in state.moved.values():
        if moved.namespace in unreadable:
            continue  # not known this pass: never taken for gone
        sts = current.get(moved.namespace)
        if sts is None:
            moved.ready = True  # gone (removed): nothing to wait for
            continue
        if _asleep(sts):
            moved.woke_at = None
            if (
                not moved.ready
                and now - moved.at > settings.ready_within_s
                and _on(sts, settings.image)
            ):
                moved.ready = True
            continue
        if moved.woke_at is None:
            moved.woke_at = now
    failed = _check_wakes(current, unreadable, settings, state, now, health)
    # Stuck boxes go back whatever else happens, the rollout stopped included.
    _roll_back(kube, current, unreadable, settings, state, now)
    if stopped_before:
        state.ask = frozenset(state.checks) | frozenset(state.capacity)
        return state
    if failed is not None:
        _stop(state, failed)
        return state
    state.update_open = True
    state.blocked = None
    if state.capacity:
        # The capacity pause: the cluster has no room for boxes already moved, so nothing more moves (and Core
        # stops nothing for the update) until their starts go through. Core retries them.
        if "capacity" not in state.said:
            state.said.add("capacity")
            logger.error(
                "Box operator ALERT: the box image update is paused for room: the cluster has no room to start"
                " %d box(es) it moved; nothing more moves until they start (Core retries them)",
                len(state.capacity),
            )
        state.movable = frozenset()
        state.critical_movable = frozenset()
        state.backlog = []
        state.stage = state.stage or "rest"
        return state
    if "capacity" in state.said:
        state.said.discard("capacity")
        logger.warning("Box image update goes on: the boxes it moved found room.")
    kept_back = _kept_back(state)
    pending = {
        ns: sts
        for ns, sts in current.items()
        if ns not in kept_back and any(image != settings.image for image in _images(sts))
    }
    if settings.urgency == "critical":
        groups: dict[str, list[str]] = {"critical": sorted(pending)}
    else:
        groups = {"dropped": [], "rest": [], "critical": []}
        for ns, sts in pending.items():
            stage = _stage_of(_images(sts), settings)
            if _behind_on_critical(_images(sts), state.history):
                stage = "critical"  # as for a critical target: no cap
            groups[stage].append(ns)
        if not groups["critical"]:
            del groups["critical"]
    at = _move_pass(kube, groups, current, settings, state, now)
    if at is None:
        # Nothing left to move: the boxes moved still to come ready, if any.
        waiting = [m.stage for m in state.moved.values() if not m.ready]
        at = max(waiting, key=STAGES.index, default=None)
    state.stage = at or ("done" if current else "idle")
    return state


def _read_by_name(
    kube: RolloutKube, namespace: str, current: dict[str, dict], unreadable: set[str]
) -> str | None:
    """One box read by name into `current` (left out when it's gone); a failed read puts it in `unreadable` and
    returns the error's name."""
    try:
        sts = kube.statefulset(namespace)
    except Exception as error:  # one box's read never decides for the others
        unreadable.add(namespace)
        return type(error).__name__
    if sts is not None:
        current[namespace] = sts
    return None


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


def _roll_back(
    kube: RolloutKube,
    current: dict[str, dict],
    unreadable: set[str],
    settings: RolloutSettings,
    state: Rollout,
    now: float,
) -> None:
    """Move each stuck box (`Rollout.stuck`, never came ready on the target) back to the image it ran before its
    move (`Rollout.previous`), at most `max_rollbacks_per_pass` a pass, only while asleep (read again just before
    the write, at the version read; Core puts one still awake to sleep, from `stuck` in the health question). Never
    to an image `allowed_images` doesn't name. One with nothing to go back to is left for a person. Then each box
    moved back is watched on its old image: one that doesn't come ready there either is marked
    `rollback_failed`, and is never moved again for this target."""
    left = settings.max_rollbacks_per_pass
    moved_back = 0
    for ns in sorted(state.stuck):
        if ns in unreadable:
            continue
        sts = current.get(ns)
        if sts is None:
            state.stuck.discard(ns)  # gone
            continue
        previous = state.previous.get(ns)
        if previous is None or previous == settings.image or previous not in settings.allowed:
            state.stuck.discard(ns)
            state.left_for_a_person.add(ns)
            logger.warning(
                "Box stuck on the target image has no allowed image to go back to (%s); not moved back:"
                " namespace=%s",
                "none known" if previous is None else short_digest(previous) or "unpinned",
                ns,
            )
            continue
        if left <= 0 or not _asleep(sts):
            continue  # a later pass; Core puts an awake one to sleep
        try:
            fresh = kube.statefulset(ns)
            if fresh is None or not _asleep(fresh):
                continue
            kube.update_image(ns, previous, fresh)
        except BoxChanged:
            continue
        except Exception as error:  # one box's write never stops the others'
            logger.warning(
                "Stuck box not moved back (%s); next pass: namespace=%s", type(error).__name__, ns
            )
            continue
        left -= 1
        moved_back += 1
        state.stuck.discard(ns)
        state.rolled_back.add(ns)
        state.rollback_watch[ns] = None
        state.moved.pop(ns, None)
        state.checks.pop(ns, None)
    if moved_back:
        logger.warning(
            "Box image update moved %d stuck box(es) back to the image they ran before; %d moved back for this"
            " target",
            moved_back,
            len(state.rolled_back),
        )
        if settings.urgency == "critical" and "rolled_back" not in state.said:
            state.said.add("rolled_back")
            logger.error(
                "Box operator ALERT: boxes stuck on a critical update were moved back to their old image: target=%s"
                " count=%d (they stay on it until a new target)",
                short_digest(settings.image) or "unpinned",
                len(state.rolled_back),
            )
    failed_now = 0
    for ns, awake_since in list(state.rollback_watch.items()):
        if ns in unreadable:
            continue
        sts = current.get(ns)
        if sts is None:
            del state.rollback_watch[ns]
            continue
        if _ready(sts):
            del state.rollback_watch[ns]  # back up on its old image
            continue
        if _asleep(sts):
            if awake_since is not None and now - awake_since >= ASLEEP_FAILURE_AFTER_S:
                failed_now += 1
                del state.rollback_watch[ns]
                state.rollback_failed.add(ns)
            continue
        if awake_since is None:
            state.rollback_watch[ns] = now
        elif now - awake_since > settings.ready_within_s:
            failed_now += 1
            del state.rollback_watch[ns]
            state.rollback_failed.add(ns)
    if failed_now and "rollback_failed" not in state.said:
        state.said.add("rollback_failed")
        logger.error(
            "Box operator ALERT: boxes moved back from the target didn't come ready on their old image either:"
            " target=%s count=%d (not moved again; listed on Core's Alerts tab)",
            short_digest(settings.image) or "unpinned",
            len(state.rollback_failed),
        )


def note_moved_back(
    state: Rollout,
    namespace: str,
    settings: RolloutSettings | None = None,
    owner: str | None = None,
) -> bool:
    """A box Core moved back to its previous image because it didn't start on the target after its owner's press.

    It's raised to the team (this ALERT line pages, and Core raises its own alert for the box), and, given the
    rollout's `settings`, it counts towards the stop as a failed wake of the rollout's own does: once per box, and
    at most one box per owner (`owner`, by keyed id, where known). Reaching the threshold stops the rollout here and
    now, so Update now is no longer offered. Whether it stopped. The rollout leaves the box on its old image
    (`press_held`) until the target changes."""
    state.moved.pop(namespace, None)
    state.checks.pop(namespace, None)
    state.press_held.add(namespace)
    logger.error(
        "Box operator ALERT: a box didn't start on its new image at its owner's press and was moved back: "
        "namespace=%s",
        namespace,
    )
    if settings is None or state.stopped is not None or state.image != settings.image:
        return False
    if namespace in state.counted or (owner is not None and owner in state.counted_owners):
        state.uncounted.add(namespace)
        return False
    if owner is not None:
        state.counted_owners.add(owner)
    state.counted.add(namespace)
    state.failed.add(namespace)
    state.checked += 1
    state.failures += 1
    logger.warning(
        "Box didn't start on the target image at its owner's press: namespace=%s failures=%d checked=%d",
        namespace,
        state.failures,
        state.checked,
    )
    needed = max(
        settings.stop_after_failures, math.ceil(settings.stop_failure_share * state.checked)
    )
    if state.failures < needed:
        return False
    state.stop_reason = "failures"
    _stop(state, namespace)
    return True


def _stop(state: Rollout, namespace: str) -> None:
    """Stop the rollout on `namespace`'s failure, the one that reached the threshold."""
    state.stopped = namespace
    state.held = True
    state.movable = frozenset()
    state.ask = frozenset()
    state.backlog = []
    state.update_open = False
    logger.error(
        "Box operator ALERT: a box didn't come ready on its new image; rollout stopped: namespace=%s"
        " reason=%s failures=%d checked=%d boxes=%s (set a new rollout.resume to carry on)",
        namespace,
        state.stop_reason,
        state.failures,
        state.checked,
        ",".join(sorted(state.counted)[:MAX_NAMED_FAILURES]),
    )


def _move_pass(
    kube: RolloutKube,
    groups: dict[str, list[str]],
    current: dict[str, dict],
    settings: RolloutSettings,
    state: Rollout,
    now: float,
) -> str | None:
    """Every box in `groups` (by stage, in order) that's asleep moves now, whatever the boxes moved before it are
    doing; the ones awake are `movable`, for Core to put to sleep. The last stage with boxes left, or None."""
    state.movable = frozenset(ns for boxes in groups.values() for ns in boxes)
    state.critical_left = len(groups.get("critical", []))
    state.critical_movable = frozenset(groups.get("critical", []))
    # Under the speed limit: boxes Core put to sleep for this update first (awake and movable at the last pass,
    # asleep now), so they wake on the new image soon, then boxes on a dropped image, then the rest.
    put_to_sleep = state.awake_movable
    order: list[tuple[str, str]] = []
    for stage in sorted(groups, key=_move_rank):
        order += [(stage, ns) for ns in groups[stage] if ns in put_to_sleep]
    for stage in sorted(groups, key=_move_rank):
        order += [(stage, ns) for ns in groups[stage] if ns not in put_to_sleep]
    by_stage: dict[str, int] = dict.fromkeys(groups, 0)
    # A critical update puts speed first: its boxes aren't held to the speed limit. One chunk moves in this pass and
    # the rest wait in `backlog` for the chunks right after (`drain_backlog`), with the operator's claims in between.
    critical = [(stage, ns) for stage, ns in order if stage == "critical"]
    rest = [(stage, ns) for stage, ns in order if stage != "critical"]
    # Where each box this pass may move comes from, saved before any write: of the asleep ones only (an awake box
    # isn't moved, and doesn't use up the pass's room), as many as the pass can move.
    asleep_critical = [ns for _, ns in critical if _asleep(current[ns])][:CRITICAL_CHUNK]
    asleep_rest = [ns for _, ns in rest if _asleep(current[ns])][: settings.max_moves_per_pass]
    _note_previous(state, current, asleep_critical + asleep_rest, settings)
    left = settings.max_moves_per_pass
    chunk = CRITICAL_CHUNK
    state.backlog = []
    for stage, ns in critical:
        if chunk <= 0:
            if _asleep(current[ns]):
                state.backlog.append(ns)
            continue
        moved = _move_asleep(kube, [ns], current, stage, settings, state, now, chunk)
        by_stage[stage] += moved
        chunk -= moved
    for stage, ns in rest:
        if left <= 0:
            break
        moved = _move_asleep(kube, [ns], current, stage, settings, state, now, left)
        by_stage[stage] += moved
        left -= moved
    state.awake_movable = frozenset(ns for ns in state.movable if not _asleep(current[ns]))
    moved_now = sum(by_stage.values())
    if moved_now:
        logger.info(
            "Box image update pass moved %d box(es) to the target image: %s",
            moved_now,
            " ".join(f"{stage}={n}" for stage, n in by_stage.items() if n),
        )
    at = next((stage for stage in reversed(groups) if groups[stage]), None)
    if at is None:
        return None
    state.blocked = None if moved_now else "no_boxes_asleep"
    _note_stall(state, at, len(state.movable), moved_now, settings, now)
    return at


def move_first(
    kube: RolloutKube, state: Rollout, settings: RolloutSettings, namespaces: list[str], now: float
) -> int:
    """Move the boxes Core holds a wake for (behind on a critical update) right away: each read again
    just before its write and moved only if asleep and not on the target yet. How many moved."""
    if state.stopped is not None or settings.paused or state.image != settings.image:
        return 0
    current: dict[str, dict] = {}
    for ns in namespaces:
        if ns in _kept_back(state):
            continue  # moved back from this target, or held off it by a press: never sent forward again
        try:
            sts = kube.statefulset(ns)
        except Exception as error:  # Core asks again
            logger.warning("Box not read for its move (%s): namespace=%s", type(error).__name__, ns)
            continue
        if sts is not None and _asleep(sts) and not _on(sts, settings.image):
            current[ns] = sts
    _note_previous(state, current, list(current), settings)
    moved = _move_asleep(
        kube, list(current), current, "critical", settings, state, now, len(current)
    )
    if moved:
        logger.info("Box image update moved %d box(es) Core holds a wake for.", moved)
    return moved


def drain_backlog(kube: RolloutKube, state: Rollout, settings: RolloutSettings, now: float) -> int:
    """The next chunk (`CRITICAL_CHUNK`) of the critical boxes a pass left (`Rollout.backlog`), each read again just
    before its write and moved only if still asleep. How many moved."""
    chunk, state.backlog = state.backlog[:CRITICAL_CHUNK], state.backlog[CRITICAL_CHUNK:]
    if state.stopped is not None or settings.paused or state.image != settings.image:
        state.backlog = []
        return 0
    current: dict[str, dict] = {}
    for ns in chunk:
        if ns in _kept_back(state):
            continue
        try:
            sts = kube.statefulset(ns)
        except Exception as error:  # this box waits for the next pass
            logger.warning("Box not read for its move (%s): namespace=%s", type(error).__name__, ns)
            continue
        if sts is not None and _asleep(sts) and not _on(sts, settings.image):
            current[ns] = sts
    _note_previous(state, current, list(current), settings)
    moved = _move_asleep(
        kube, list(current), current, "critical", settings, state, now, len(current)
    )
    if moved:
        logger.info(
            "Box image update moved %d more critical box(es) to the target image; %d left.",
            moved,
            len(state.backlog),
        )
    return moved


def _kept_back(state: Rollout) -> set[str]:
    """The boxes never moved to this target again until it changes: moved back from it (stuck, or a failed
    rollback), or held off it by a press that failed on it."""
    return state.rolled_back | state.rollback_failed | state.press_held


def _note_previous(
    state: Rollout, current: dict[str, dict], namespaces: list[str], settings: RolloutSettings
) -> None:
    """Keep, for each box about to be moved (asleep, not on the target, not moved back from it), the one image it
    runs now: what it goes back to if it gets stuck on the target. Saved before the first write
    (`RolloutSettings.before_moves`), so a restart never loses where a moved box came from."""
    noted = False
    for ns in namespaces:
        sts = current.get(ns)
        if sts is None or not _asleep(sts) or ns in state.previous:
            continue
        images = set(_images(sts))
        if len(images) == 1:
            (image,) = images
            if isinstance(image, str) and image != settings.image:
                state.previous[ns] = image
                noted = True
    if noted and settings.before_moves is not None:
        settings.before_moves(state)


def _move_asleep(
    kube: RolloutKube,
    namespaces: list[str],
    current: dict[str, dict],
    stage: str,
    settings: RolloutSettings,
    state: Rollout,
    now: float,
    limit: int,
) -> int:
    """Move each of `namespaces` that is asleep to the target image, at most `limit` of them (the rest go on a later
    pass). How many moved. A box this pass's first read found awake isn't read again: it can't be moved this pass."""
    moved_now = 0
    for ns in namespaces:
        if moved_now >= limit:
            break
        if not _asleep(current[ns]):
            continue
        try:
            sts = kube.statefulset(ns)  # again, just before the write
            if sts is None or not _asleep(sts):
                continue
            if ns not in state.previous:
                # Where it comes from, if the pass didn't save it already: saved before the write all the same.
                _note_previous(state, {ns: sts}, [ns], settings)
            # At the version just read (replicas 0): a wake since then
            # makes the API server refuse it, and the box waits a pass.
            kube.update_image(ns, settings.image, sts)
        except BoxChanged:
            logger.info("Box changed before its image update; next pass: namespace=%s", ns)
            continue
        except Exception as error:  # one box's write never stops the others'
            logger.warning(
                "Box not moved to the target image (%s); next pass: namespace=%s",
                type(error).__name__,
                ns,
            )
            continue
        state.moved[ns] = Moved(ns, stage, now)
        moved_now += 1
        logger.debug("Box moved to the target image: namespace=%s stage=%s", ns, stage)
    return moved_now


def _note_stall(
    state: Rollout, stage: str, boxes: int, moved_now: int, settings: RolloutSettings, now: float
) -> None:
    """A stage whose boxes are all awake (boxes that never sleep) can't move: say so once it has held the rollout up
    for a while."""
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
SUMMARY_STAGES = {"dropped": "dropped", "rest": "rest", "critical": "critical"}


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
        # No pass has got that far (paused or stopped since the operator started): the latest stage moved, if any.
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

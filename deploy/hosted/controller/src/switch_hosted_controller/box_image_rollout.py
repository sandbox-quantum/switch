"""The box operator's update pass: moving asleep boxes to the target image.

A box is only ever moved while it's asleep (its `box` StatefulSet at 0 replicas, read again just before the patch,
so a wake in between is never raced), through `BoxImageKubeApi.update_image`, the one write the cluster lets the
operator make to an existing box.

How it moves depends on the update's urgency:

- `low` and `high`: boxes whose image has dropped off `allowed_images` and the canary boxes move on each pass
  they're asleep. Everyone else waits only until a canary's wake on the new image is proven (the canary gate: ready
  for the soak, and healthy where Core says); from then on every asleep box that isn't on the target yet moves on
  each pass. While the gate holds, Core is asked to wake canaries asleep on the target (`Rollout.wake`), the gate
  pages after `CANARY_GATE_ALERT_S`, and configured canaries that aren't live are said (an ALERT when none is: the
  gate is then skipped, as before).
- `critical`: no canary gate. Every asleep box that isn't on the target yet moves on each pass, canaries or not.

Either way a box never waits for the boxes moved before it to wake, so a box that went quiet fast moves on the next
pass, and Core is told every box whose turn has come (`movable`) so it can put any quiet one to sleep for the update.

Whatever the urgency, every wake of a box on the target image is checked from the live boxes, whether this rollout
moved it or not and however long it slept first (`_check_wakes`). A wake is proven once the box has been ready for
`soak_s` without a break and Core, where it says (`Health`), has its controllers connected on the image with no
container restart. One that doesn't come ready within `ready_within_s` of its wake (or isn't proven by `soak_s` after
that), or goes back to sleep after `ASLEEP_FAILURE_AFTER_S` awake without coming ready, fails. A canary's failed wake stops the rollout at once; anyone
else's count towards the stop threshold (`stop_after_failures` failed wakes, or `stop_failure_share` of the wakes
checked if more). A stop (an alert) holds until the target changes or `rollout.resume` is given a new word.
`paused` stops it at the next pass.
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
# A box on the target that is seen awake this long without coming ready and then goes back to sleep (Core stops a box
# whose start failed) fails its wake; one asleep again sooner is checked at its next wake.
ASLEEP_FAILURE_AFTER_S = 3 * 60.0
# A box ready on the target must stay ready this long, without a break, before its wake counts as proven.
DEFAULT_SOAK_S = 5 * 60.0
# The rollout stops once this many wakes have failed, or this share of the wakes checked if that is more; a canary's
# failed wake stops it at once.
DEFAULT_STOP_AFTER_FAILURES = 3
DEFAULT_STOP_FAILURE_SHARE = 0.02
# The stop ALERT names at most this many of the boxes whose failed wakes counted (namespaces only).
MAX_NAMED_FAILURES = 20
DEFAULT_MAX_MOVES_PER_PASS = 150
# A critical update moves its boxes in chunks this size, with no cap on the total: the operator claims between
# chunks so new boxes aren't held up.
CRITICAL_CHUNK = 150
# The earlier targets the rollout remembers, with their urgency.
MAX_HISTORY = 20
# The order boxes are moved in within a pass, under the speed limit (after boxes Core put to sleep for the update).
MOVE_ORDER = ("canary", "dropped", "rest", "critical")


def _move_rank(stage: str) -> int:
    """A stage's place in `MOVE_ORDER`; one it doesn't name goes last."""
    return MOVE_ORDER.index(stage) if stage in MOVE_ORDER else len(MOVE_ORDER)


# The canary gate holding everyone else back this long raises an ALERT.
CANARY_GATE_ALERT_S = 30 * 60.0
# Core's word on the boxes' health (`Health`) is used for this long after it was given; older, the pass goes on the
# StatefulSet's readiness and the soak alone.
HEALTH_FRESH_S = 5 * 60.0
STAGES = ("dropped", "canary", "rest", "critical")
URGENCIES = ("critical", "high", "low")
# A stage the operator once had, as kept in a saved rollout from before: what it stands for now.
OLD_STAGES = {"tenth": "rest"}


class PassFailed(Exception):
    """No box's StatefulSet could be read this pass: nothing is decided, and the last pass's `movable` stands."""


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
    urgency: str = "low"  # `URGENCIES`: `critical` skips the canary gate
    soak_s: float = DEFAULT_SOAK_S  # ready this long without a break proves a wake
    stop_after_failures: int = DEFAULT_STOP_AFTER_FAILURES
    stop_failure_share: float = DEFAULT_STOP_FAILURE_SHARE
    # A word that, when it changes, lifts a stop (`rollout.resume`); None: nothing to lift.
    resume: str | None = None
    # The most boxes moved in one pass: a speed limit, so a pass (and the claims waiting on it) stays short when
    # the gate opens on a large fleet. Canaries go first, then boxes on a dropped image.
    max_moves_per_pass: int = DEFAULT_MAX_MOVES_PER_PASS
    # A canary proves the image only on Core's word that it's healthy: readiness alone (Core silent, or a Core from
    # before) leaves it unproven and the gate shut. False only to roll out with a Core from before.
    canary_needs_core: bool = True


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
    # Why it stopped: `canary` (a canary failed) or `failures` (the threshold was reached).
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
    # that failed (each counted once), and a canary proven on it this rollout.
    checked: int = 0
    failures: int = 0
    failed: set[str] = field(default_factory=set)
    canary_passed: bool = False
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
    # Canaries on the target that are asleep while the gate holds, for Core to wake (not saved).
    wake: frozenset[str] = frozenset()
    # Since when the canary gate has held everyone else back, and whether that has been alerted.
    gate_since: float | None = None
    gate_alerted: bool = False
    # The configured canaries last found not live (not saved), so each change is said once.
    canaries_missing: frozenset[str] = frozenset()
    # The movable boxes the last pass found awake (not saved): asleep now, Core most likely put them to sleep.
    awake_movable: frozenset[str] = frozenset()
    # Boxes on dropped images moving ahead of the canary have been said, for this target (not saved).
    dropped_noted: bool = False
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
    # Boxes their owner had moved to this target (an `update` action): Core watches those starts, so the rollout's
    # own check of wakes leaves them out, and a press never stops the fleet's rollout.
    pressed: set[str] = field(default_factory=set)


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


def _behind_on_critical(images: list[Any], history: list[tuple[str, str]]) -> bool:
    """Whether a box on `images` hasn't received a critical update among the earlier targets (`history`, oldest
    first): one after the latest target it runs, or any if it runs none the history knows."""
    on = max((i for i, (image, _) in enumerate(history) if image in images), default=-1)
    return any(urgency == "critical" for _, urgency in history[on + 1 :])


def _canary_unproven(
    state: Rollout, settings: RolloutSettings, current: dict[str, dict], unreadable: set[str]
) -> bool:
    """With canary boxes configured (and present, or there but unread this pass), none of them has yet run the new
    image well this rollout (`_check_wakes`), whether this rollout moved it or it was already there (an operator that
    lost its progress). A canary whose read failed counts as present: a transient error never opens the gate."""
    if not any(ns in current or ns in unreadable for ns in settings.canary):
        return False
    return not state.canary_passed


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
        if _asleep(sts):
            state.proven.discard(ns)
            check = state.checks.pop(ns, None)
            if (
                check is not None
                and (not check.was_ready or check.core_unhealthy)
                and check.last_awake - check.awake_since >= ASLEEP_FAILURE_AFTER_S
            ):
                if _fail(ns, "back asleep without coming ready", check, settings, state):
                    return ns
            continue
        if ns in state.proven:
            continue
        check = state.checks.get(ns)
        if check is None:
            moved = state.moved.get(ns)
            if (
                first
                and _ready(sts)
                and ns not in settings.canary
                and (moved is None or moved.came_ready)
            ):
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
        needs_core = ns in settings.canary and settings.canary_needs_core
        soaking = False
        if _ready(sts):
            check.was_ready = True
            if check.ready_since is None:
                check.ready_since = now
            soaked = now - check.ready_since >= settings.soak_s
            if soaked and (says == "healthy" or (says == "unknown" and not needs_core)):
                _prove(ns, settings, state)
                continue
            if soaked and needs_core and says in ("unknown", "pending"):
                continue  # ready and soaked, waiting for Core's word: no verdict either way
            soaking = says != "not_healthy"
        else:
            check.ready_since = None  # a break: the soak starts again
        awake_for = now - check.awake_since
        if (awake_for > settings.ready_within_s and not soaking) or (
            awake_for > settings.ready_within_s + settings.soak_s
        ):
            why = "not healthy within the wait" if check.was_ready else "not ready within the wait"
            if _fail(ns, why, check, settings, state):
                return ns
    state.ask = frozenset(state.checks)
    return None


def _prove(ns: str, settings: RolloutSettings, state: Rollout) -> None:
    state.checks.pop(ns, None)
    state.proven.add(ns)
    state.checked += 1
    moved = state.moved.get(ns)
    if moved is not None:
        moved.ready = moved.came_ready = True
    if ns in settings.canary and not state.canary_passed:
        state.canary_passed = True
        logger.info("Box image update canary came ready on the target image: namespace=%s", ns)


def _fail(ns: str, why: str, check: Check, settings: RolloutSettings, state: Rollout) -> bool:
    """Counts a failed wake. Whether it stops the rollout: a canary's always; anyone else's once the failures reach
    `stop_after_failures`, or `stop_failure_share` of the wakes checked if that is more (one slow box among
    thousands isn't a bad image). Only a box that ran well before its move counts (Core said so, or a pass saw it
    ready on an older image, or Core doesn't say): one already broken (a full disk, a broken setup) fails without
    counting. And at most one box per owner counts (Core names each box's owner by keyed id), so one person can't
    stop the rollout by failing their own boxes."""
    state.checks.pop(ns, None)
    state.failed.add(ns)
    moved = state.moved.get(ns)
    if moved is not None:
        moved.ready = True  # no longer waited for
    if check.ran_before is False and ns not in state.seen_well and ns not in settings.canary:
        state.uncounted.add(ns)
        logger.warning(
            "Box didn't come ready on the target image (%s), not counted: it hasn't run well before: namespace=%s",
            why,
            ns,
        )
        return False
    if (
        check.owner is not None
        and check.owner in state.counted_owners
        and ns not in settings.canary
    ):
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
    if ns in settings.canary:
        state.stop_reason = "canary"
        return True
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
                " wake(s) of %d checked; the counts start again, and canaries are checked again at their next wake.",
                state.stopped,
                state.stop_reason,
                state.failures,
                state.checked,
            )
            state.stopped = state.stop_reason = None
            state.failures = state.checked = 0
            state.counted_owners.clear()
            state.counted.clear()
            # Boxes that failed stay failed for this target (not counted again, so they can't stop it again); a
            # canary is checked again at its next wake, so the gate can open.
            state.failed -= settings.canary
    held_now = settings.paused or state.stopped is not None
    if state.held and not held_now:
        state.generation += 1
        logger.info("Box image rollout goes on after a hold: generation=%d", state.generation)
    state.held = held_now
    state.critical_left = 0
    if settings.paused or state.stopped is not None:
        # Held: nothing to move, wake or ask Core about until it goes on.
        state.movable = frozenset()
        state.wake = state.ask = frozenset()
        state.backlog = []
        state.canaries_passed = False
        if settings.paused:
            logger.info("Box image rollout paused.")
        return state
    namespaces = sorted(set(boxes) - state.press_held)
    for held in state.press_held:
        state.moved.pop(held, None)
    current: dict[str, dict] = {}
    unreadable: set[str] = set()
    last_error = ""
    for namespace in namespaces:
        try:
            sts = kube.statefulset(namespace)
        except Exception as error:  # one box's read never decides for the others
            unreadable.add(namespace)
            last_error = type(error).__name__
            continue
        if sts is not None:
            current[namespace] = sts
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
    if failed is not None:
        state.stopped = failed
        state.held = True
        state.movable = frozenset()
        state.wake = state.ask = frozenset()
        state.backlog = []
        state.canaries_passed = False
        logger.error(
            "Box operator ALERT: a box didn't come ready on its new image; rollout stopped: namespace=%s"
            " reason=%s failures=%d checked=%d boxes=%s (set a new rollout.resume to carry on)",
            failed,
            state.stop_reason,
            state.failures,
            state.checked,
            ",".join(sorted(state.counted)[:MAX_NAMED_FAILURES]),
        )
        return state
    # Only a canary that has run the target proves it: with none configured (or none present) nothing is proven, so
    # an owner's press is never taken even though the rollout itself goes ahead.
    state.canaries_passed = any(ns in current for ns in settings.canary) and not _canary_unproven(
        state, settings, current, unreadable
    )
    _watch_canaries(state, settings, now, sum(ns in current for ns in settings.canary))
    state.blocked = None
    pending = {
        ns: sts
        for ns, sts in current.items()
        if any(image != settings.image for image in _images(sts))
    }
    if settings.urgency == "critical":
        # No canary gate: no canary to wake, no gate to time.
        state.wake = frozenset()
        state.gate_since = None
        state.gate_alerted = False
        state.stage = _move_pass(
            kube, {"critical": sorted(pending)}, current, settings, state, now
        ) or ("done" if current else "idle")
        return state
    groups: dict[str, list[str]] = {"dropped": [], "canary": [], "rest": [], "critical": []}
    for ns, sts in pending.items():
        stage = _stage_of(ns, _images(sts), settings)
        if stage != "canary" and _behind_on_critical(_images(sts), state.history):
            stage = "critical"  # as for a critical target: no gate
        groups["rest" if stage == "later" else stage].append(ns)
    if not groups["critical"]:
        del groups["critical"]
    # The canary must actually run the new image once before anyone else gets it: a canary that only slept past the
    # wait proves nothing.
    if groups["rest"]:
        _note_missing_canaries(current, unreadable, settings, state)
    gated = bool(groups["rest"]) and _canary_unproven(state, settings, current, unreadable)
    if gated:
        del groups["rest"]
        _note_dropped(groups["dropped"], current, settings, state)
    at = _move_pass(kube, groups, current, settings, state, now, gated)
    state.wake = frozenset()
    if gated:
        at = "canary"
        # A canary on the target that stays asleep proves nothing: Core is asked to wake it.
        state.wake = frozenset(
            ns
            for ns in settings.canary
            if ns in current
            and _asleep(current[ns])
            and _on(current[ns], settings.image)
            and ns not in state.failed
        )
        # Unless the canaries left are all awake (`no_boxes_asleep`), the gate holds it up, once no moved canary is
        # still within its wait.
        if not (groups["canary"] and state.blocked):
            in_wait = any(ns in settings.canary for ns in state.checks) or any(
                not m.ready and m.namespace in settings.canary for m in state.moved.values()
            )
            state.blocked = None if in_wait else "waiting_on_canaries"
        _note_gate(groups, settings, state, now)
    else:
        state.gate_since = None
        state.gate_alerted = False
    if at is None:
        # Nothing left to move: the boxes moved still to come ready, if any.
        waiting = [m.stage for m in state.moved.values() if not m.ready]
        at = max(waiting, key=STAGES.index, default=None)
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
    move, and the rollout leaves it on its old image (`press_held`) until the target changes."""
    state.moved.pop(namespace, None)
    state.checks.pop(namespace, None)
    state.press_held.add(namespace)
    logger.error(
        "Box operator ALERT: a box didn't start on its new image at its owner's press and was moved back: "
        "namespace=%s",
        namespace,
    )


def _note_missing_canaries(
    current: dict[str, dict], unreadable: set[str], settings: RolloutSettings, state: Rollout
) -> None:
    """Configured canaries that aren't live boxes: a warning when some are missing, and an ALERT when none is live,
    as the canary gate is then skipped (canaries removed, or a typo). Once per target and set of missing boxes."""
    missing = frozenset(settings.canary - set(current) - unreadable)
    if not missing or missing == state.canaries_missing:
        state.canaries_missing = missing
        return
    state.canaries_missing = missing
    if len(missing) == len(settings.canary):
        logger.error(
            "Box operator ALERT: no configured canary box is live; the canary gate is skipped: configured=%d",
            len(settings.canary),
        )
    else:
        logger.warning(
            "Box image update: %d of %d configured canary box(es) aren't live: %s",
            len(missing),
            len(settings.canary),
            " ".join(sorted(missing)),
        )


def _note_dropped(
    dropped: list[str], current: dict[str, dict], settings: RolloutSettings, state: Rollout
) -> None:
    """Boxes on an image `allowed_images` no longer names move before a canary has proven the target. Right for an
    image dropped as bad; a mistake when the last target was left off the list (an update published on top of
    another), as then most boxes skip the canary. Said once per target."""
    if not dropped or state.dropped_noted:
        return
    state.dropped_noted = True
    images = sorted(
        {
            short_digest(image) or "unpinned"
            for ns in dropped
            for image in _images(current[ns])
            if image != settings.image and image not in settings.allowed
        }
    )
    logger.warning(
        "Box image update: %d box(es) run images not in allowed_images (%s); they move now, before a canary proves"
        " the target. If one of those images is still good (the last target, say), add it to allowed_images.",
        len(dropped),
        " ".join(images),
    )


def _note_gate(
    groups: dict[str, list[str]], settings: RolloutSettings, state: Rollout, now: float
) -> None:
    """The canary gate holding everyone else back for over `CANARY_GATE_ALERT_S`: one ALERT, saying what it waits
    on (canaries asleep on the target, being checked, or still to move)."""
    if state.gate_since is None:
        state.gate_since = now
        return
    if state.gate_alerted or now - state.gate_since <= CANARY_GATE_ALERT_S:
        return
    state.gate_alerted = True
    logger.error(
        "Box operator ALERT: the canary gate has held the box image rollout for %d minutes: canaries asleep on the"
        " target=%d, being checked=%d, still to move=%d",
        int((now - state.gate_since) // 60),
        len(state.wake),
        sum(ns in settings.canary for ns in state.checks),
        len(groups["canary"]),
    )


def _move_pass(
    kube: RolloutKube,
    groups: dict[str, list[str]],
    current: dict[str, dict],
    settings: RolloutSettings,
    state: Rollout,
    now: float,
    gated: bool = False,
) -> str | None:
    """Every box in `groups` (by stage, in order) that's asleep moves now, whatever the boxes moved before it are
    doing; the ones awake are `movable`, for Core to put to sleep. The last stage with boxes left, or None. While
    the canary gate holds (`gated`), only the canaries can stall it: boxes on a dropped image move whenever they
    sleep, and hold no one up."""
    state.movable = frozenset(ns for boxes in groups.values() for ns in boxes)
    state.critical_left = len(groups.get("critical", []))
    # Under the speed limit: canaries first, then boxes Core put to sleep for this update (awake and movable at
    # the last pass, asleep now), so they wake on the new image soon, then boxes on a dropped image, then the rest.
    put_to_sleep = state.awake_movable
    order = [("canary", ns) for ns in groups.get("canary", [])]
    for stage in sorted((g for g in groups if g != "canary"), key=_move_rank):
        order += [(stage, ns) for ns in groups[stage] if ns in put_to_sleep]
    for stage in sorted((g for g in groups if g != "canary"), key=_move_rank):
        order += [(stage, ns) for ns in groups[stage] if ns not in put_to_sleep]
    by_stage: dict[str, int] = dict.fromkeys(groups, 0)
    # A critical update puts speed first: its boxes (canaries aside) aren't held to the speed limit. One chunk moves
    # in this pass and the rest wait in `backlog` for the chunks right after (`drain_backlog`), with the operator's
    # claims in between.
    critical = [(stage, ns) for stage, ns in order if stage == "critical"]
    others = [(stage, ns) for stage, ns in order if stage != "critical"]
    canaries = [item for item in others if item[0] == "canary"]
    rest = [item for item in others if item[0] != "canary"]
    left = settings.max_moves_per_pass
    for stage, ns in canaries:
        if left <= 0:
            break
        moved = _move_asleep(kube, [ns], current, stage, settings, state, now, left)
        by_stage[stage] += moved
        left -= moved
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
    if gated and not groups["canary"]:
        state.blocked_since = None  # every canary moved: the gate's own alert covers the wait
    elif gated:
        _note_stall(state, "canary", len(groups["canary"]), by_stage["canary"], settings, now)
    else:
        _note_stall(state, at, len(state.movable), moved_now, settings, now)
    return at


def move_first(
    kube: RolloutKube, state: Rollout, settings: RolloutSettings, namespaces: list[str], now: float
) -> int:
    """Move the boxes Core holds a wake for (behind on a critical update) right away, gate or not: each read again
    just before its write and moved only if asleep and not on the target yet. How many moved."""
    if state.stopped is not None or settings.paused or state.image != settings.image:
        return 0
    current: dict[str, dict] = {}
    for ns in namespaces:
        try:
            sts = kube.statefulset(ns)
        except Exception as error:  # Core asks again
            logger.warning("Box not read for its move (%s): namespace=%s", type(error).__name__, ns)
            continue
        if sts is not None and _asleep(sts) and not _on(sts, settings.image):
            current[ns] = sts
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
        try:
            sts = kube.statefulset(ns)
        except Exception as error:  # this box waits for the next pass
            logger.warning("Box not read for its move (%s): namespace=%s", type(error).__name__, ns)
            continue
        if sts is not None and _asleep(sts) and not _on(sts, settings.image):
            current[ns] = sts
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

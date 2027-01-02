from __future__ import annotations

import copy

import pytest

from switch_hosted_controller.box_image_rollout import (
    Moved,
    Rollout,
    RolloutSettings,
    rollout_pass,
    rollout_summary,
    summary_for_older_core,
)
from switch_hosted_controller.box_image_update import BoxChanged, BoxImageKubeApi, image_patch

OLD = "registry.example/box@sha256:" + "1" * 64
NEW = "registry.example/box@sha256:" + "2" * 64
DROPPED = "registry.example/box@sha256:" + "3" * 64


def ns(i: int) -> str:
    return f"agents-box-k1-{i:016x}"


class Kube:
    def __init__(self, boxes: dict[str, str], awake: set[str] | None = None):
        self.sts = {
            n: {
                "spec": {
                    "replicas": 1 if n in (awake or set()) else 0,
                    "template": {"spec": {"containers": [{"name": "box", "image": img}]}},
                },
                "status": {},
            }
            for n, img in boxes.items()
        }
        self.updated: list[str] = []

    def statefulset(self, namespace):  # type: ignore[no-untyped-def]
        return copy.deepcopy(self.sts.get(namespace))

    def update_image(self, namespace, image, sts=None):  # type: ignore[no-untyped-def]
        assert sts is not None, "the patch is built from the asleep read"
        if self.__dict__.get("woken_between") == namespace:
            self.sts[namespace]["spec"]["replicas"] = 1
            raise BoxChanged()
        assert self.sts[namespace]["spec"]["replicas"] == 0, "never moves an awake box"
        for c in self.sts[namespace]["spec"]["template"]["spec"]["containers"]:
            c["image"] = image
        self.updated.append(namespace)

    def wake(self, namespace, ready=True):  # type: ignore[no-untyped-def]
        self.sts[namespace]["spec"]["replicas"] = 1
        self.sts[namespace]["status"] = {"readyReplicas": 1 if ready else 0}


def settings(**over):  # type: ignore[no-untyped-def]
    return RolloutSettings(
        **{
            "image": NEW,
            "allowed": frozenset({OLD}),
            "soak_s": 0,
            **over,
        }
    )


def test_every_asleep_box_moves_in_the_first_pass_with_no_canary_stage():
    """No canary boxes: a low or high update moves every asleep box from the first pass on the target, waiting for no
    box to come ready first."""
    kube = Kube({ns(i): OLD for i in range(1, 22)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert sorted(kube.updated) == sorted(kube.sts)
    assert state.stage == "rest" and state.blocked is None and state.update_open


def test_an_awake_box_is_never_moved():
    kube = Kube({ns(1): OLD}, awake={ns(1)})
    rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated == []


def test_a_box_on_a_dropped_digest_moves_first_whatever_the_stage():
    kube = Kube({ns(1): OLD, ns(2): DROPPED, ns(3): OLD})
    rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated[0] == ns(2)


def test_a_box_that_doesn_t_come_ready_after_its_wake_stops_the_rollout(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 5)} | {ns(5): DROPPED}, awake={ns(5)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, state, 30)  # first seen awake: its clock starts
    assert state.stopped is None
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.stopped == ns(1)
    assert any("didn't come ready" in r.message for r in caplog.records)
    kube.sts[ns(5)]["spec"]["replicas"] = 0
    rollout_pass(kube, kube.sts, s, state, 200)
    assert ns(5) not in kube.updated  # stopped: nothing more moves


def test_a_late_wake_gets_its_full_wait_from_the_wake():
    """Woken briefly, asleep again before it was due, then woken hours later: timed from that wake, not the move."""
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    kube.sts[ns(1)]["spec"]["replicas"] = 0  # back asleep before it was due
    state = rollout_pass(kube, kube.sts, s, state, 20)
    state = rollout_pass(kube, kube.sts, s, state, 5000)
    assert state.moved[ns(1)].ready  # slept past the wait: it no longer holds the stage up
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 5010)
    state = rollout_pass(kube, kube.sts, s, state, 5050)
    assert state.stopped is None  # within its wait from this wake
    state = rollout_pass(kube, kube.sts, s, state, 5080)
    assert state.stopped == ns(1)  # and checked: it never came ready


def test_a_box_that_slept_past_the_wait_is_still_checked_when_it_finally_wakes(caplog):  # type: ignore[no-untyped-def]
    """Marked done for the stage by sleeping past the wait, then woken a day later: the wake is checked like any."""
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.moved[ns(2)].ready and state.stage == "done"
    kube.wake(ns(2), ready=False)
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, state, 86_400)
    state = rollout_pass(kube, kube.sts, s, state, 86_400 + 61)
    assert state.stopped == ns(2)
    assert any("didn't come ready" in r.message for r in caplog.records)


def test_a_box_made_on_the_target_is_checked_from_the_live_boxes_alone():
    """Not in the saved moves at all (made on the target, or its record trimmed): its wake is still checked."""
    kube = Kube({ns(1): NEW, ns(2): OLD}, awake={ns(1)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert ns(1) not in state.moved
    state = rollout_pass(kube, kube.sts, s, state, 61)
    assert state.stopped == ns(1)
    assert (state.failures, state.checked) == (1, 1)


def test_a_box_ready_when_the_operator_starts_isn_t_counted_again():
    kube = Kube({ns(1): NEW, ns(2): NEW}, awake={ns(1), ns(2)})
    kube.wake(ns(1))
    kube.wake(ns(2))
    state = rollout_pass(kube, kube.sts, settings(), Rollout(image=NEW), 0)
    assert state.checked == 0 and state.proven == {ns(1), ns(2)}


def test_a_box_core_stops_after_its_start_failed_counts_as_a_failure():
    """Seen awake and never ready for three minutes, then asleep again (Core gave up on its start): a failure, not a
    box quietly done."""
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=900, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 60)
    state = rollout_pass(kube, kube.sts, s, state, 240)
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 300)
    assert ns(1) in state.failed and state.stopped == ns(1)


def test_a_box_asleep_again_soon_after_its_wake_is_checked_at_the_next_one():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=900)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 60)
    state = rollout_pass(kube, kube.sts, s, state, 120)
    kube.sts[ns(1)]["spec"]["replicas"] = 0  # a minute awake: someone paused it, say
    state = rollout_pass(kube, kube.sts, s, state, 180)
    assert not state.failed and state.stopped is None and ns(1) not in state.checks


def test_a_moved_box_still_asleep_past_the_wait_counts_as_done():
    """Nobody woke a moved box: once its patch has applied and it has slept past the wait, it holds nothing up."""
    kube = Kube({ns(i): OLD for i in range(1, 12)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert len(kube.updated) == 11
    state = rollout_pass(kube, kube.sts, s, state, 30)
    assert state.stage == "rest"  # moved, still within the wait
    state = rollout_pass(kube, kube.sts, s, state, 61)
    assert all(m.ready for m in state.moved.values()) and state.stage == "done"
    assert not state.failed


def test_everyone_goes_with_the_dropped_boxes():
    """Dropped images never hold a stage up: the dropped box and everyone else go in one pass."""
    kube = Kube({ns(i): OLD for i in range(1, 11)} | {ns(11): DROPPED})
    rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated[0] == ns(11)
    assert sorted(kube.updated) == sorted(kube.sts)


def test_a_read_without_a_resource_version_is_never_patched():
    import pytest

    sts = {
        "spec": {
            "replicas": 0,
            "template": {"spec": {"containers": [{"name": "box", "image": OLD}]}},
        }
    }
    with pytest.raises(ValueError):
        image_patch(sts, NEW)


def test_a_stage_whose_boxes_never_sleep_raises_one_stall_alert(caplog):  # type: ignore[no-untyped-def]
    """A box that never sleeps can never be moved, and the rollout waits on it: one alert says so."""
    kube = Kube({ns(1): OLD, ns(2): OLD}, awake={ns(1)})
    s = settings(ready_within_s=60)
    caplog.set_level("ERROR")
    state = Rollout()
    for now in (0, 60, 121, 200, 300):
        state = rollout_pass(kube, kube.sts, s, state, now)
    assert kube.updated == [ns(2)]
    assert len([r for r in caplog.records if "stalled" in r.message]) == 1


def test_a_new_target_starts_over():
    kube = Kube({ns(1): OLD})
    state = Rollout(image=OLD, stopped=ns(1))
    rollout_pass(kube, kube.sts, settings(), state, 0)
    assert kube.updated == [ns(1)]


def test_a_wake_between_the_read_and_the_patch_skips_the_box_this_pass():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    kube.woken_between = ns(1)
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert ns(1) not in state.moved
    assert kube.updated == [ns(2)]


def test_a_409_from_the_api_server_is_box_changed():
    from urllib.error import HTTPError

    import pytest

    sts = {
        "metadata": {"resourceVersion": "41"},
        "spec": {
            "replicas": 0,
            "template": {"spec": {"containers": [{"name": "box", "image": OLD}]}},
        },
    }

    def call(method, path, body=None):  # type: ignore[no-untyped-def]
        assert method == "PATCH" and body["metadata"]["resourceVersion"] == "41"
        raise HTTPError(path, 409, "conflict", {}, None)  # type: ignore[arg-type]

    with pytest.raises(BoxChanged):
        BoxImageKubeApi(call).update_image(ns(1), NEW, sts)


# ---- the summary each claim reports, for Core's rollout metrics ----


def _counts(summary, stage):  # type: ignore[no-untyped-def]
    return summary["boxes"][stage]


def test_summary_walks_the_stages_with_their_counts():
    kube = Kube({ns(i): OLD for i in range(1, 22)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    summary = rollout_summary(state, paused=False)
    assert summary["image"] == "2" * 12
    assert summary["stage"] == "rest"
    assert summary["blocked"] == []
    assert _counts(summary, "rest") == {"moved": 21, "waiting_to_wake": 21, "ready": 0}
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 20)
    summary = rollout_summary(state, paused=False)
    assert _counts(summary, "rest") == {"moved": 21, "waiting_to_wake": 20, "ready": 1}
    for n in kube.updated[1:]:
        kube.wake(n)
    state = rollout_pass(kube, kube.sts, settings(), state, 40)
    assert rollout_summary(state, paused=False)["stage"] == "done"
    assert set(rollout_summary(state, paused=False)["boxes"]) == {
        "dropped",
        "rest",
    }  # `critical` only for a critical update, and no `canary`


def test_summary_dropped_stage_and_idle_with_no_boxes():
    kube = Kube({ns(2): DROPPED, ns(3): OLD})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    # The dropped box and everyone else move together, without waiting for each other.
    assert _counts(rollout_summary(state, False), "dropped")["moved"] == 1
    assert _counts(rollout_summary(state, False), "rest")["moved"] == 1
    kube = Kube({ns(2): DROPPED}, awake={ns(2)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    summary = rollout_summary(state, False)
    assert summary["stage"] == "dropped"
    assert summary["blocked"] == ["no_boxes_asleep"]
    empty = Kube({})
    state = rollout_pass(empty, [], settings(), Rollout(), 0)
    assert rollout_summary(state, False)["stage"] == "idle"
    assert rollout_summary(Rollout(), False)["stage"] == "idle"
    assert rollout_summary(Rollout(), False)["image"] is None


def test_summary_blocked_while_paused():
    kube = Kube({ns(1): OLD})
    state = rollout_pass(kube, kube.sts, settings(paused=True), Rollout(), 0)
    assert rollout_summary(state, paused=True)["blocked"] == ["paused"]


def test_summary_blocked_once_stopped_after_a_box_didn_t_come_ready():
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 30)
    summary = rollout_summary(state, False)
    assert _counts(summary, "rest") == {"moved": 4, "waiting_to_wake": 3, "ready": 0}
    state = rollout_pass(kube, kube.sts, s, state, 100)
    summary = rollout_summary(state, False)
    assert summary["blocked"] == ["stopped_box_not_ready"]
    assert summary["stage"] == "rest"


def test_summary_blocked_when_no_box_is_asleep_to_move():
    kube = Kube({ns(i): OLD for i in range(1, 4)}, awake={ns(i) for i in range(1, 4)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    summary = rollout_summary(state, False)
    assert summary["stage"] == "rest"
    assert summary["blocked"] == ["no_boxes_asleep"]


def test_summary_after_a_restart_names_the_latest_stage_moved():
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    state.stage = None  # as read back from the saved progress
    assert rollout_summary(state, paused=True)["stage"] == "rest"


# --- Urgency: critical moves with no cap; high and low under the speed limit. ---


def critical(**over):  # type: ignore[no-untyped-def]
    return settings(urgency="critical", **over)


def test_critical_moves_every_asleep_box_at_once():
    kube = Kube({ns(i): OLD for i in range(1, 22)} | {ns(30): DROPPED})
    state = rollout_pass(kube, kube.sts, critical(), Rollout(), 0)
    assert sorted(kube.updated) == sorted(kube.sts)
    assert {m.stage for m in state.moved.values()} == {"critical"}
    assert rollout_summary(state, False)["stage"] == "critical"
    assert state.movable == frozenset(kube.sts)


def test_critical_never_moves_an_awake_box_but_takes_it_once_it_sleeps():
    """Mid-task boxes (awake) wait; each goes on the first pass after it falls asleep, without waiting for the
    boxes moved before it to wake."""
    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(2), ns(3)})
    state = rollout_pass(kube, kube.sts, critical(), Rollout(), 0)
    assert sorted(kube.updated) == [ns(1), ns(4)]
    assert {ns(2), ns(3)} <= state.movable  # still behind, and movable the moment they sleep
    kube.sts[ns(2)]["spec"]["replicas"] = (
        0  # a task ended, or Core cut a long one off at 15 minutes
    )
    state = rollout_pass(kube, kube.sts, critical(), state, 10)
    assert kube.updated[-1] == ns(2)
    assert ns(3) not in kube.updated
    assert rollout_summary(state, False)["stage"] == "critical"


def test_critical_with_every_box_awake_says_so_and_alerts_once_stalled(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)}, awake={ns(i) for i in range(1, 4)})
    s = critical(ready_within_s=60)
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert rollout_summary(state, False)["blocked"] == ["no_boxes_asleep"]
    state = rollout_pass(kube, kube.sts, s, state, 100)
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert sum("stalled" in r.message for r in caplog.records) == 1


def test_critical_still_stops_on_a_box_that_doesn_t_come_ready(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)}, awake={ns(3)})
    s = critical(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    kube.sts[ns(3)]["spec"]["replicas"] = 0
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.stopped == ns(1)
    assert ns(3) not in kube.updated  # nothing more moves once stopped
    assert state.movable == frozenset()
    assert any("didn't come ready" in r.message for r in caplog.records)


def test_critical_does_nothing_while_paused():
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    state = rollout_pass(kube, kube.sts, critical(paused=True), Rollout(), 0)
    assert kube.updated == []
    assert state.movable == frozenset()


def test_high_and_low_both_move_everyone_at_once():
    for urgency in ("high", "low"):
        kube = Kube({ns(i): OLD for i in range(1, 12)})
        rollout_pass(kube, kube.sts, settings(urgency=urgency), Rollout(), 0)
        assert sorted(kube.updated) == sorted(kube.sts), urgency


def test_movable_names_only_the_boxes_whose_turn_has_come():
    """What the operator tells Core it would move now: every box behind on the target, from the first pass (no box
    waits behind a canary). The asleep ones move in the pass; the awake ones are for Core to put to sleep."""
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED}, awake={ns(1), ns(2), ns(9)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert state.movable == frozenset({ns(9), ns(1), ns(2), ns(3), ns(4), ns(5)})
    assert sorted(kube.updated) == [ns(3), ns(4), ns(5)]
    kube.sts[ns(1)]["spec"]["replicas"] = 0  # falls asleep: moves on the next pass
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert ns(1) in kube.updated
    assert state.movable == frozenset(
        {ns(9), ns(1), ns(2)}
    )  # as the pass found them, before its moves


# The words a Core from before this change takes in a summary (main's `RolloutStage` and `RolloutMovingStage`).
OLD_CORE_STAGES = {"dropped", "canary", "ten_percent", "rest", "done", "idle"}
OLD_CORE_MOVING = {"dropped", "canary", "ten_percent", "rest"}


def _old_core_takes(summary) -> bool:  # type: ignore[no-untyped-def]
    return summary["stage"] in OLD_CORE_STAGES and set(summary["boxes"]) <= OLD_CORE_MOVING


def test_a_low_or_high_summary_uses_only_words_an_older_core_takes():
    for urgency in ("low", "high"):
        kube = Kube({ns(i): OLD for i in range(1, 6)})
        state = rollout_pass(kube, kube.sts, settings(urgency=urgency), Rollout(), 0)
        assert _old_core_takes(rollout_summary(state, False)), urgency
        assert "canary" not in rollout_summary(state, False)["boxes"]
        kube.wake(ns(1))
        state = rollout_pass(kube, kube.sts, settings(urgency=urgency), state, 10)
        assert _old_core_takes(rollout_summary(state, False)), urgency
    assert _old_core_takes(rollout_summary(Rollout(image=NEW, stage="rest"), False))


def test_a_critical_summary_for_an_older_core_counts_its_boxes_as_rest():
    kube = Kube({ns(i): OLD for i in range(1, 4)}, awake={ns(3)})
    state = rollout_pass(kube, kube.sts, critical(), Rollout(), 0)
    summary = rollout_summary(state, False)
    assert not _old_core_takes(summary)
    older = summary_for_older_core(summary)
    assert _old_core_takes(older)
    assert older["stage"] == "rest"
    assert older["boxes"]["rest"] == {"moved": 2, "waiting_to_wake": 2, "ready": 0}
    assert older["blocked"] == summary["blocked"] and older["image"] == summary["image"]


# ---- a box gone to sleep since the list began ----


class ListedKube(Kube):
    """With the list: `listed` is the list as it began, which can be older than the boxes are now. Every read by name
    is counted."""

    def __init__(self, boxes, awake=None):  # type: ignore[no-untyped-def]
        super().__init__(boxes, awake)
        self.listed = copy.deepcopy(self.sts)
        self.by_name: list[str] = []

    def statefulsets(self):  # type: ignore[no-untyped-def]
        return copy.deepcopy(self.listed)

    def statefulset(self, namespace):  # type: ignore[no-untyped-def]
        self.by_name.append(namespace)
        return super().statefulset(namespace)

    def sleep(self, namespace):  # type: ignore[no-untyped-def]
        self.sts[namespace]["spec"]["replicas"] = 0
        self.sts[namespace]["status"] = {}


@pytest.mark.parametrize("urgency", ["critical", "high"])
def test_a_box_that_went_to_sleep_after_the_list_began_moves_on_the_next_pass(urgency):
    """Core puts a box the pass would move to sleep for the update; the list behind the next pass began before that,
    so it still shows the box awake. It is read by name all the same and moved on that pass, as on main, rather than
    a list later."""
    boxes = {ns(i): OLD for i in range(1, 6)}
    kube = ListedKube(boxes, awake=set(boxes))
    over = {"urgency": urgency}
    state = rollout_pass(kube, kube.sts, settings(**over), Rollout(), 0)
    assert kube.updated == [] and ns(3) in state.movable  # all awake: nothing to move, all movable
    kube.sleep(ns(3))  # Core puts it to sleep for the update; the list still says awake
    state = rollout_pass(kube, kube.sts, settings(**over), state, 60)
    assert kube.updated == [ns(3)]


def test_boxes_the_list_shows_awake_and_nobody_moves_are_never_read_by_name():
    boxes = {ns(i): OLD for i in range(1, 50)}
    kube = ListedKube(boxes, awake=set(boxes))
    kube.listed[ns(7)]["spec"]["replicas"] = 0
    kube.sleep(ns(7))
    rollout_pass(kube, kube.sts, settings(urgency="critical"), Rollout(), 0)
    assert kube.by_name == [ns(7)] and kube.updated == [ns(7)]  # only the box the list shows asleep


def test_the_boxes_read_again_as_possibly_asleep_are_bounded_and_taken_in_turn(monkeypatch):
    from switch_hosted_controller import box_image_rollout

    monkeypatch.setattr(box_image_rollout, "RECHECK_MAX", 10)
    boxes = {ns(i): OLD for i in range(1, 26)}
    kube = ListedKube(boxes, awake=set(boxes))
    over = settings(urgency="critical")
    state = rollout_pass(kube, kube.sts, over, Rollout(), 0)
    seen: set[str] = set()
    for t in range(1, 4):
        kube.by_name.clear()
        state = rollout_pass(kube, kube.sts, over, state, 60 * t)
        assert len(kube.by_name) == 10
        seen |= set(kube.by_name)
    assert seen == set(boxes)  # in three passes every movable box was looked at


def test_a_long_watch_list_never_crowds_out_a_box_core_put_to_sleep(monkeypatch):
    """The moved boxes still watched and the awake boxes Core may have put to sleep have a `RECHECK_MAX` each: with
    far more boxes watched than that, a movable box asleep since the list began is still read by name and moved."""
    from switch_hosted_controller import box_image_rollout

    monkeypatch.setattr(box_image_rollout, "RECHECK_MAX", 5)
    boxes = {ns(i): OLD for i in range(1, 34)}
    awake = {ns(31), ns(32), ns(33)}
    kube = ListedKube(boxes, awake=awake)
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert len(kube.updated) == 30 and awake <= state.movable  # 30 moved, none ready: all watched
    kube.listed = copy.deepcopy(kube.sts)  # a list taken now
    kube.sleep(ns(33))  # Core puts it to sleep after the list began
    kube.by_name.clear()
    rollout_pass(kube, kube.sts, settings(), state, 60)
    assert kube.updated[-1] == ns(33)
    assert len(set(kube.by_name)) <= 2 * 5  # both budgets, nothing more


def test_a_moved_box_that_came_ready_after_the_list_began_counts_as_ready_that_pass():
    """A moved box woke and came ready after the list began: the list still shows it asleep on the new image. It's
    read by name (moved, not yet ready), so its wake counts on that pass, as on main, rather than a list later."""
    boxes = {ns(i): OLD for i in range(1, 6)}
    kube = ListedKube(boxes)
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert sorted(kube.updated) == sorted(boxes)  # no canary stage: every asleep box moves
    kube.listed = copy.deepcopy(kube.sts)  # a list taken now: every box moved, asleep
    kube.wake(ns(1))  # it wakes and comes ready on the new image, after the list began
    kube.by_name.clear()
    state = rollout_pass(kube, kube.sts, settings(), state, 60)
    assert ns(1) in kube.by_name
    assert state.moved[ns(1)].ready
    assert not state.moved[ns(2)].ready


# --- No waiting between moves: each box moves the first pass it's asleep. ---


def test_a_box_that_falls_asleep_later_moves_without_waiting_for_the_others_to_wake():
    kube = Kube({ns(i): OLD for i in range(1, 8)}, awake={ns(3), ns(4)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert sorted(kube.updated) == sorted({ns(1), ns(2), ns(5), ns(6), ns(7)})
    assert state.blocked is None and state.stage == "rest"
    # None of those has woken yet, but a box falling asleep now moves on the next pass anyway.
    kube.sts[ns(3)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, settings(), state, 30)
    assert kube.updated[-1] == ns(3)
    assert not state.moved[ns(2)].ready
    assert state.stage == "rest" and state.blocked is None
    kube.sts[ns(4)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, settings(), state, 40)
    assert sorted(kube.updated) == sorted(kube.sts)
    assert state.stage == "rest"  # the moved boxes are still to wake ready
    for n in kube.updated:
        kube.wake(n)
    state = rollout_pass(kube, kube.sts, settings(), state, 50)
    assert state.stage == "done"


def test_everyone_moves_at_once_awake_ones_movable():
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED}, awake={ns(4)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated[0] == ns(9)
    assert sorted(kube.updated) == sorted(set(kube.sts) - {ns(4)})
    assert state.movable == frozenset(kube.sts)
    assert {m.stage for m in state.moved.values()} == {"dropped", "rest"}


def test_movable_is_everyone_still_behind_and_awake():
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED}, awake={ns(1), ns(2), ns(9)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert {ns(3), ns(4), ns(5)} <= set(kube.updated)
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert ns(1) in kube.updated
    state = rollout_pass(kube, kube.sts, settings(), state, 30)
    assert state.movable == frozenset({ns(9), ns(2)})  # still awake: Core may put them to sleep
    assert state.blocked == "no_boxes_asleep"


def test_a_later_box_that_doesn_t_come_ready_counts_but_one_alone_doesn_t_stop_the_rollout(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(4)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    kube.wake(ns(2), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 20)
    kube.sts[ns(4)]["spec"]["replicas"] = 0
    caplog.set_level("WARNING")
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.stopped is None and ns(2) in state.failed
    assert ns(4) in kube.updated  # the others carry on
    assert any("didn't come ready on the target image" in r.message for r in caplog.records)
    assert not any(r.levelname == "ERROR" for r in caplog.records)


def test_low_with_every_box_behind_awake_alerts_once_stalled(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(2, 5)}, awake={ns(i) for i in range(2, 5)})
    s = settings(ready_within_s=60)
    caplog.set_level("ERROR")
    state = Rollout()
    for now in (0, 60, 121, 200, 300):
        state = rollout_pass(kube, kube.sts, s, state, now)
    assert kube.updated == []
    assert rollout_summary(state, False)["blocked"] == ["no_boxes_asleep"]
    assert sum("stalled" in r.message for r in caplog.records) == 1


def test_a_new_target_starts_over_and_moves_everyone_asleep_at_once():
    newer = "registry.example/box@sha256:" + "4" * 64
    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(3)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert ns(2) in kube.updated
    kube.updated.clear()
    s = settings(image=newer, allowed=frozenset({OLD, NEW}))
    state = rollout_pass(kube, kube.sts, s, state, 20)
    assert state.image == newer
    assert sorted(kube.updated) == [ns(1), ns(2), ns(4)]
    assert state.stage == "rest"


def test_a_box_left_waiting_by_an_older_operator_holds_no_one_up():
    """Progress saved mid-stage by an operator that waited between stages: a box it moved that hasn't woken yet no
    longer holds the others back."""
    kube = Kube({ns(1): NEW, ns(2): NEW, ns(3): OLD}, awake={ns(1)})
    kube.wake(ns(1))
    state = Rollout(image=NEW, moved={ns(2): Moved(ns(2), "rest", 0)})
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert kube.updated == [ns(3)]
    assert state.stage == "rest"


# --- A pass that can't read everything: decided for what it could read, never an empty movable list. ---


def test_one_box_s_failed_read_leaves_the_others_decided_and_never_takes_it_for_gone(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings()
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert len(kube.updated) == 4
    read = kube.statefulset

    def flaky(namespace):  # type: ignore[no-untyped-def]
        if namespace == ns(2):
            raise OSError("timeout")
        return read(namespace)

    kube.statefulset = flaky  # type: ignore[method-assign]
    caplog.set_level("WARNING")
    state = rollout_pass(kube, kube.sts, s, state, 10)
    assert not state.moved[ns(2)].ready  # not known this pass: still waited for, not "gone"
    assert "couldn't read 1 box(es) (OSError)" in caplog.text


def test_a_pass_that_can_read_no_box_raises_and_keeps_the_last_movable():
    import pytest

    from switch_hosted_controller.box_image_rollout import PassFailed

    kube = Kube({ns(1): OLD, ns(2): OLD}, awake={ns(1), ns(2)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert state.movable == {ns(1), ns(2)}

    def broken(namespace):  # type: ignore[no-untyped-def]
        raise OSError("cluster away")

    kube.statefulset = broken  # type: ignore[method-assign]
    with pytest.raises(PassFailed):
        rollout_pass(kube, kube.sts, settings(), state, 10)
    assert state.movable == {ns(1), ns(2)}


def test_a_box_the_first_read_found_awake_isn_t_read_again():
    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(1), ns(2), ns(3)})
    reads: list[str] = []
    read = kube.statefulset

    def counted(namespace):  # type: ignore[no-untyped-def]
        reads.append(namespace)
        return read(namespace)

    kube.statefulset = counted  # type: ignore[method-assign]
    rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert sorted(reads) == sorted([ns(1), ns(2), ns(3), ns(4), ns(4)])  # only the asleep one twice


def test_one_box_s_failed_write_leaves_the_others_moved(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    write = kube.update_image

    def flaky(namespace, image, sts=None):  # type: ignore[no-untyped-def]
        if namespace == ns(2):
            raise OSError("timeout")
        return write(namespace, image, sts)

    kube.update_image = flaky  # type: ignore[method-assign]
    caplog.set_level("INFO")
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert sorted(state.moved) == [ns(1), ns(3)]
    assert "Box not moved to the target image (OSError)" in caplog.text


def test_moves_are_summed_up_in_one_line_per_pass(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED})
    caplog.set_level("INFO")
    rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    lines = [r for r in caplog.records if r.levelname == "INFO" and "moved" in r.message]
    assert [r.message for r in lines] == [
        "Box image update pass moved 6 box(es) to the target image: dropped=1 rest=5"
    ]


# --- Health: ready for the soak without a break, and Core's word where it gives one. ---


def _health(asked, healthy=(), not_healthy=(), at=0.0):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.box_image_rollout import Health

    return Health(frozenset(asked), frozenset(healthy), frozenset(not_healthy), at)


def test_a_wake_is_proven_only_after_the_soak_without_a_break():
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(soak_s=300, ready_within_s=900)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 60)
    state = rollout_pass(kube, kube.sts, s, state, 300)
    assert ns(1) not in state.proven
    kube.wake(ns(1), ready=False)  # a break: the soak starts again
    state = rollout_pass(kube, kube.sts, s, state, 360)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 420)
    state = rollout_pass(kube, kube.sts, s, state, 700)
    assert ns(1) not in state.proven
    state = rollout_pass(kube, kube.sts, s, state, 720)
    assert ns(1) in state.proven and state.checked == 1


def test_a_crash_loop_that_flashes_ready_never_proves_the_image_and_fails():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=300, ready_within_s=600, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    now = 0
    for i in range(20):
        now += 60
        kube.wake(ns(1), ready=bool(i % 2))
        state = rollout_pass(kube, kube.sts, s, state, now)
        if state.stopped:
            break
    assert state.stopped == ns(1) and ns(1) not in state.proven
    assert now <= 60 + 600 + 300 + 60


def test_core_saying_not_healthy_keeps_a_ready_box_unproven_until_it_fails():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60, ready_within_s=600, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    assert state.ask == {ns(1)}
    for now in range(70, 611, 60):
        state = rollout_pass(
            kube, kube.sts, s, state, now, _health([ns(1)], not_healthy=[ns(1)], at=now)
        )
        assert ns(1) not in state.proven
    state = rollout_pass(
        kube, kube.sts, s, state, 700, _health([ns(1)], not_healthy=[ns(1)], at=700)
    )
    assert state.stopped == ns(1)


def test_core_saying_healthy_proves_it_after_the_soak():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    # Core answers but wasn't asked about it yet: wait for its word.
    state = rollout_pass(kube, kube.sts, s, state, 80, _health([], at=80))
    assert ns(1) not in state.proven
    state = rollout_pass(kube, kube.sts, s, state, 90, _health([ns(1)], healthy=[ns(1)], at=85))
    assert ns(1) in state.proven


def test_a_box_core_can_t_say_for_or_a_stale_answer_goes_on_readiness_and_the_soak():
    for health in (_health([ns(1)], at=80), _health([], at=-1000)):
        kube = Kube({ns(1): OLD, ns(2): OLD})
        s = settings(soak_s=60)
        state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
        kube.wake(ns(1))
        state = rollout_pass(kube, kube.sts, s, state, 10)
        state = rollout_pass(kube, kube.sts, s, state, 80, health)
        assert ns(1) in state.proven


def test_a_brand_new_box_made_on_the_target_soaks_before_its_wake_is_proven():
    kube = Kube({ns(1): NEW, ns(2): OLD}, awake={ns(1)})
    kube.wake(ns(1))
    s = settings(soak_s=300)
    # Made after this operator's first pass (one ready then was checked by the operator before).
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW, baseline_done=True), 0)
    assert ns(1) not in state.proven and kube.updated == [ns(2)]  # nobody waits for it
    state = rollout_pass(kube, kube.sts, s, state, 300)
    assert ns(1) in state.proven


# --- The stop threshold: several failed wakes, or a share of those checked. ---


def _fail_wake(kube, state, s, box, now):  # type: ignore[no-untyped-def]
    kube.wake(box, ready=False)
    state = rollout_pass(kube, kube.sts, s, state, now)
    return rollout_pass(kube, kube.sts, s, state, now + s.ready_within_s + 1)


def test_the_rollout_stops_at_the_third_failed_wake_by_default(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): NEW for i in range(1, 10)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    caplog.set_level("ERROR")
    state = _fail_wake(kube, state, s, ns(1), 100)
    state = _fail_wake(kube, state, s, ns(2), 200)
    assert state.stopped is None and state.failures == 2
    state = _fail_wake(kube, state, s, ns(3), 300)
    assert state.stopped == ns(3) and state.stop_reason == "failures"
    assert any("reason=failures failures=3 checked=3" in r.message for r in caplog.records)


def test_with_many_wakes_checked_it_takes_the_share_to_stop():
    kube = Kube({ns(i): NEW for i in range(1, 10)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW, checked=250), 0)
    for i, box in enumerate((ns(1), ns(2), ns(3), ns(4)), start=1):
        state = _fail_wake(kube, state, s, box, 100 * i)
        assert state.stopped is None, i  # 4 of 254 is under ceil(2% of 254) = 6
    state = _fail_wake(kube, state, s, ns(5), 500)
    assert state.stopped is None
    state = _fail_wake(kube, state, s, ns(6), 600)
    assert (state.failures, state.checked) == (6, 256) and state.stopped == ns(6)


def test_no_box_s_failed_wake_stops_the_rollout_alone():
    """No one box stops the rollout at once: only the threshold does."""
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60, urgency="critical")
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    state = _fail_wake(kube, state, s, ns(1), 100)
    assert state.stopped is None and state.failures == 1


def test_a_new_resume_word_lifts_the_stop_once(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): OLD}, awake={ns(9)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    state = _fail_wake(kube, state, s, ns(1), 100)
    assert state.stopped == ns(1)
    kube.sts[ns(9)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert ns(9) not in kube.updated  # stopped: nothing moves
    caplog.set_level("WARNING")
    resumed = settings(ready_within_s=60, resume="fixed-1", stop_after_failures=1)
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, resumed, state, 300)
    assert state.stopped is None and (state.failures, state.checked) == (0, 0)
    assert "resumed by rollout.resume" in caplog.text
    assert ns(9) in kube.updated  # moving again
    # The same word doesn't lift a later stop.
    state = _fail_wake(kube, state, resumed, ns(2), 500)
    assert state.stopped == ns(2)
    state = rollout_pass(kube, kube.sts, resumed, state, 900)
    assert state.stopped == ns(2)


def test_boxes_on_a_dropped_image_move_first_and_awake_ones_stay_movable():
    kube = Kube({ns(1): OLD, ns(2): OLD, ns(7): DROPPED, ns(8): DROPPED}, awake={ns(8)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated[0] == ns(7) and sorted(kube.updated) == [ns(1), ns(2), ns(7)]
    assert state.moved[ns(7)].stage == "dropped"
    assert ns(8) in state.movable


# --- Only a box that ran well before its move counts towards a stop. ---


def _health_ran(asked, ran_before, at, never_ran=None):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.box_image_rollout import Health

    never = set(asked) - set(ran_before) if never_ran is None else set(never_ran)
    return Health(
        frozenset(asked),
        frozenset(),
        frozenset(),
        at,
        frozenset(ran_before),
        True,
        {},
        frozenset(never),
    )


def test_a_box_core_says_never_ran_well_before_fails_without_counting(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): NEW for i in range(1, 6)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    caplog.set_level("WARNING")
    for i, box in enumerate((ns(1), ns(2), ns(3), ns(4)), start=1):
        kube.wake(box, ready=False)
        state = rollout_pass(kube, kube.sts, s, state, 100 * i)
        state = rollout_pass(
            kube, kube.sts, s, state, 100 * i + 61, _health_ran([box], [], 100 * i + 30)
        )
    assert state.stopped is None and state.failures == 0
    assert {ns(1), ns(2), ns(3), ns(4)} <= state.failed
    assert "not counted: it hasn't run well before" in caplog.text


def test_a_box_that_ran_well_before_counts_whether_core_or_the_operator_saw_it():
    kube = Kube({ns(1): NEW, ns(2): NEW, ns(3): OLD}, awake={ns(3)})
    kube.wake(ns(3))  # ready on the old image: the operator sees it ran well
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80, _health_ran([ns(1)], [ns(1)], 50))
    assert state.stopped == ns(1) and state.failures == 1


def test_without_core_s_word_every_failure_counts_as_before():
    kube = Kube({ns(1): NEW, ns(2): NEW})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80)
    assert state.stopped == ns(1)


def test_a_resume_keeps_known_failing_boxes_failed(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): NEW for i in range(1, 6)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    caplog.set_level("ERROR")
    for i, box in enumerate((ns(2), ns(3), ns(4)), start=1):
        state = _fail_wake(kube, state, s, box, 100 * i)
    assert state.stopped == ns(4)
    alert = [r.message for r in caplog.records if "rollout stopped" in r.message][-1]
    assert f"boxes={ns(2)},{ns(3)},{ns(4)}" in alert
    resumed = settings(ready_within_s=60, resume="r1")
    for box in (ns(2), ns(3), ns(4)):
        kube.sts[box]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, resumed, state, 500)
    assert state.stopped is None and {ns(2), ns(3), ns(4)} <= state.failed
    # They fail again: not counted again, so no resume loop.
    for i, box in enumerate((ns(2), ns(3), ns(4)), start=6):
        state = _fail_wake(kube, state, resumed, box, 100 * i)
    assert state.stopped is None and state.failures == 0


# --- A speed limit on moves per pass, so a pass stays short when a new target reaches a large fleet. ---


def test_at_most_the_cap_moves_in_one_pass_dropped_boxes_first():
    kube = Kube({ns(i): OLD for i in range(1, 1001)} | {ns(2000): DROPPED})
    s = settings(urgency="low", max_moves_per_pass=150)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert kube.updated[0] == ns(2000) and len(kube.updated) == 150
    state = rollout_pass(kube, kube.sts, s, state, 60)
    assert len(kube.updated) == 300
    assert len(state.movable) == 1001 - 150  # every box still behind stays movable


def test_the_cap_defaults_to_150():
    from switch_hosted_controller.box_image_rollout import RolloutSettings

    defaults = RolloutSettings(image=NEW, allowed=frozenset())
    assert defaults.max_moves_per_pass == 150


def test_other_boxes_still_go_on_readiness_when_core_can_t_say():
    kube = Kube({ns(1): NEW, ns(2): NEW})
    s = settings(soak_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(2))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80)
    assert ns(2) in state.proven


def _health_owned(asked, owners, at):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.box_image_rollout import Health

    return Health(
        frozenset(asked), frozenset(), frozenset(), at, frozenset(asked), True, dict(owners)
    )


# --- One owner can't stop the rollout alone: at most one counted failure per owner. ---


def test_failures_count_at_most_once_per_owner():
    kube = Kube({ns(i): NEW for i in range(1, 8)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    owner = {ns(1): "k1-owner-a", ns(2): "k1-owner-a", ns(3): "k1-owner-a", ns(4): "k1-owner-b"}
    for i, box in enumerate((ns(1), ns(2), ns(3)), start=1):
        kube.wake(box, ready=False)
        state = rollout_pass(kube, kube.sts, s, state, 100 * i)
        state = rollout_pass(
            kube, kube.sts, s, state, 100 * i + 61, _health_owned([box], owner, 100 * i + 30)
        )
    assert state.failures == 1 and state.stopped is None  # one owner, three boxes: one failure
    assert {ns(2), ns(3)} <= state.uncounted


def test_without_core_naming_owners_every_failure_counts_as_before():
    kube = Kube({ns(i): NEW for i in range(1, 5)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    for i, box in enumerate((ns(1), ns(2), ns(3)), start=1):
        state = _fail_wake(kube, state, s, box, 100 * i)
    assert state.stopped == ns(3)


# --- A hold and a resume make a new generation, which Core uses to start every box's clock again. ---


def test_a_stop_and_resume_between_passes_makes_a_new_generation():
    kube = Kube({ns(i): NEW for i in range(1, 4)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    state = _fail_wake(kube, state, s, ns(1), 100)
    assert state.stopped == ns(1) and state.generation == 0
    state = rollout_pass(kube, kube.sts, settings(ready_within_s=60, resume="go"), state, 200)
    assert state.stopped is None and state.generation == 1


def test_a_pause_and_unpause_makes_a_new_generation():
    kube = Kube({ns(1): NEW})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(image=NEW), 0)
    state = rollout_pass(kube, kube.sts, settings(paused=True), state, 60)
    state = rollout_pass(kube, kube.sts, settings(paused=True), state, 120)
    assert state.generation == 0
    state = rollout_pass(kube, kube.sts, settings(), state, 180)
    assert state.generation == 1


def test_a_box_core_can_t_say_for_counts():
    """Neither known to have run well nor known never to have: unknown, so its failure counts."""
    kube = Kube({ns(1): NEW, ns(2): NEW})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80, _health_ran([ns(1)], [], 50, never_ran=[]))
    assert state.stopped == ns(1) and state.failures == 1


def test_the_stop_alert_names_exactly_the_boxes_counted_since_the_last_resume(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): NEW for i in range(1, 9)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    for i, box in enumerate((ns(1), ns(2), ns(3)), start=1):
        state = _fail_wake(kube, state, s, box, 100 * i)
    assert state.stopped == ns(3)
    resumed = settings(ready_within_s=60, resume="r")
    state = rollout_pass(kube, kube.sts, resumed, state, 500)
    caplog.set_level("ERROR")
    for i, box in enumerate((ns(4), ns(5), ns(6)), start=6):
        state = _fail_wake(kube, state, resumed, box, 100 * i)
    alert = [r.message for r in caplog.records if "rollout stopped" in r.message][-1]
    assert "failures=3" in alert and f"boxes={ns(4)},{ns(5)},{ns(6)} " in alert


def test_under_the_cap_boxes_core_put_to_sleep_go_first():
    """Boxes awake and movable at the last pass and asleep now were most likely put to sleep by Core for this update:
    they move before boxes on a dropped image and the rest, so they wake on the new image soon."""
    kube = Kube({ns(i): OLD for i in range(1, 40)} | {ns(90): DROPPED}, awake={ns(30), ns(31)})
    s = settings(max_moves_per_pass=2)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert kube.updated[0] == ns(90)  # nothing put to sleep yet: the dropped box first
    for box in (ns(30), ns(31)):
        kube.sts[box]["spec"]["replicas"] = 0  # Core put them to sleep
    kube.updated.clear()
    rollout_pass(kube, kube.sts, s, state, 60)
    assert kube.updated == [ns(30), ns(31)]


def test_an_unknown_stage_name_sorts_last_rather_than_raising():
    from switch_hosted_controller.box_image_rollout import _move_rank

    assert _move_rank("no-such-stage") > _move_rank("rest")


# --- Stacked updates: a box behind on any critical update is handled as critical, with no cap. ---

NEWER = "registry.example/box@sha256:" + "4" * 64


def test_critical_then_low_a_box_behind_on_both_moves_as_critical():
    """Update 1 (NEW) was critical; update 2 (NEWER) is low. A box still on OLD is behind on the critical one: it
    moves as critical (no cap). A box already on update 1 takes update 2 as low, under the speed limit."""
    kube = Kube({ns(1): NEW, ns(2): OLD, ns(3): NEW, ns(4): OLD})
    state = Rollout(image=NEW, urgency="critical")
    s = settings(image=NEWER, allowed=frozenset({OLD, NEW}), urgency="low")
    state = rollout_pass(kube, kube.sts, s, state, 0)
    assert state.history == [(NEW, "critical")]
    assert sorted(kube.updated) == [ns(1), ns(2), ns(3), ns(4)]
    assert state.moved[ns(2)].stage == state.moved[ns(4)].stage == "critical"
    assert state.moved[ns(1)].stage == state.moved[ns(3)].stage == "rest"  # on update 1: low


def test_low_then_low_moves_everyone_as_low():
    kube = Kube({ns(1): NEW, ns(2): OLD, ns(3): NEW})
    state = Rollout(image=NEW, urgency="low")
    s = settings(image=NEWER, allowed=frozenset({OLD, NEW}), urgency="low")
    state = rollout_pass(kube, kube.sts, s, state, 0)
    assert sorted(kube.updated) == [ns(1), ns(2), ns(3)]
    assert {m.stage for m in state.moved.values()} == {"rest"}


def test_a_box_on_an_image_the_history_doesn_t_know_counts_as_behind_on_every_update():
    unknown = "registry.example/box@sha256:" + "9" * 64
    kube = Kube({ns(1): NEW, ns(2): unknown})
    state = Rollout(image=NEW, urgency="critical")
    s = settings(image=NEWER, allowed=frozenset({OLD, NEW, unknown}), urgency="high")
    rollout_pass(kube, kube.sts, s, state, 0)
    assert ns(2) in kube.updated


# --- Critical: speed first. No move cap; the pass moves a chunk and leaves the rest for chunks right after. ---


def test_critical_boxes_move_in_chunks_with_no_cap_on_the_total():
    from switch_hosted_controller.box_image_rollout import CRITICAL_CHUNK, drain_backlog

    kube = Kube({ns(i): OLD for i in range(1, 10_001)})
    s = critical(max_moves_per_pass=150)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert len(kube.updated) == CRITICAL_CHUNK and len(state.backlog) == 10_000 - CRITICAL_CHUNK
    chunks = 1
    while state.backlog:
        drain_backlog(kube, state, s, 1)
        chunks += 1
    assert len(kube.updated) == 10_000 and chunks == -(-10_000 // CRITICAL_CHUNK)
    assert {m.stage for m in state.moved.values()} == {"critical"}


def test_a_backlogged_box_that_woke_meanwhile_is_left_alone():
    from switch_hosted_controller.box_image_rollout import drain_backlog

    kube = Kube({ns(i): OLD for i in range(1, 400)})
    state = rollout_pass(kube, kube.sts, critical(), Rollout(), 0)
    woken = state.backlog[0]
    kube.sts[woken]["spec"]["replicas"] = 1
    while state.backlog:
        drain_backlog(kube, state, critical(), 1)
    assert woken not in kube.updated


def test_low_and_high_keep_the_cap_and_no_backlog():
    kube = Kube({ns(i): OLD for i in range(1, 400)})
    state = rollout_pass(kube, kube.sts, settings(max_moves_per_pass=150), Rollout(), 0)
    assert len(kube.updated) == 150 and state.backlog == []


def test_a_box_whose_read_fails_waits_and_the_others_move():
    kube = Kube({ns(i): OLD for i in range(1, 6)})
    read = kube.statefulset

    def flaky(namespace):  # type: ignore[no-untyped-def]
        if namespace == ns(1):
            raise OSError("timeout")
        return read(namespace)

    kube.statefulset = flaky  # type: ignore[method-assign]
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert sorted(kube.updated) == [ns(2), ns(3), ns(4), ns(5)]
    assert ns(1) not in state.movable and state.update_open


def test_a_ready_box_core_says_is_unhealthy_that_goes_back_to_sleep_fails():
    """Ready containers but a controller that never connects: Core stops it before `ready_within_s`. Back asleep
    without ever being proven, it fails rather than being dropped."""
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60, ready_within_s=900, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 60)
    for now in range(120, 600, 60):
        state = rollout_pass(
            kube, kube.sts, s, state, now, _health([ns(1)], not_healthy=[ns(1)], at=now)
        )
    kube.sts[ns(1)]["spec"]["replicas"] = 0  # Core gave up on it
    state = rollout_pass(kube, kube.sts, s, state, 660)
    assert ns(1) in state.failed and state.stopped == ns(1)


def test_pausing_stopping_or_going_critical_drops_the_questions_and_closes_presses():
    kube = Kube({ns(1): OLD, ns(2): OLD, ns(3): OLD})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, settings(), state, 30)
    assert state.ask == {ns(1)} and state.update_open
    paused = rollout_pass(kube, kube.sts, settings(paused=True), state, 60)
    assert paused.ask == frozenset() and paused.backlog == [] and not paused.update_open
    state = rollout_pass(kube, kube.sts, settings(), paused, 90)
    assert state.ask == {ns(1)} and state.update_open


# --- The automatic rollback: stuck boxes back to the image they ran before. ---


def _stuck_after_move(kube, s, box, now=0):  # type: ignore[no-untyped-def]
    """Move every asleep box, then wake `box` and leave it never ready past its wait, then asleep (Core gave up)."""
    state = rollout_pass(kube, kube.sts, s, Rollout(), now)
    kube.wake(box, ready=False)
    state = rollout_pass(kube, kube.sts, s, state, now + 10)
    state = rollout_pass(kube, kube.sts, s, state, now + 10 + s.ready_within_s + 1)
    return state


def test_a_box_that_never_came_ready_on_the_target_goes_back_once_asleep(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings(ready_within_s=60)
    state = _stuck_after_move(kube, s, ns(1))
    assert state.stuck == {ns(1)} and state.previous[ns(1)] == OLD
    assert ns(1) not in state.left_for_a_person
    # Still awake: never moved while awake (Core puts it to sleep).
    assert kube.sts[ns(1)]["spec"]["template"]["spec"]["containers"][0]["image"] == NEW
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    caplog.set_level("WARNING")
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert kube.sts[ns(1)]["spec"]["template"]["spec"]["containers"][0]["image"] == OLD
    assert state.rolled_back == {ns(1)} and not state.stuck
    assert "moved 1 stuck box(es) back" in caplog.text
    assert "ALERT" not in caplog.text  # low: a warning, no page
    # Never moved to this target again, a resume included.
    kube.updated.clear()
    resumed = settings(ready_within_s=60, resume="again")
    state = rollout_pass(kube, kube.sts, resumed, state, 300)
    assert ns(1) not in kube.updated and ns(1) not in state.movable
    # A new target: eligible again.
    newer = "registry.example/box@sha256:" + "4" * 64
    state = rollout_pass(
        kube, kube.sts, settings(image=newer, allowed=frozenset({OLD, NEW})), state, 400
    )
    assert ns(1) in kube.updated


def test_a_box_that_came_ready_before_failing_is_left_for_a_person():
    """Disk safety: a box that ran the new image may have had its disk changed by it."""
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=60, soak_s=300)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=True)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 45)  # ready for over 30 s: it ran the new image
    kube.wake(ns(1), ready=False)  # then a crash loop
    for now in (100, 200, 500):
        state = rollout_pass(kube, kube.sts, s, state, now)
    assert ns(1) in state.failed and ns(1) in state.left_for_a_person and not state.stuck
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 600)
    assert kube.sts[ns(1)]["spec"]["template"]["spec"]["containers"][0]["image"] == NEW


def test_a_crash_loop_that_only_flashed_ready_never_ran_the_image_and_goes_back():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=60, soak_s=300)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=True)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    kube.wake(ns(1), ready=False)  # 10 s later: down again
    state = rollout_pass(kube, kube.sts, s, state, 20)
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert state.stuck == {ns(1)} and not state.left_for_a_person


def test_a_stuck_box_with_nothing_allowed_to_go_back_to_is_left_for_a_person():
    # Made on the target: no previous image.
    kube = Kube({ns(1): NEW, ns(2): OLD}, awake={ns(1)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW, baseline_done=True), 0)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert ns(1) in state.left_for_a_person and not state.rolled_back
    # A previous image no longer allowed: the same.
    kube = Kube({ns(1): DROPPED, ns(2): OLD})
    state = _stuck_after_move(kube, s, ns(1))
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 500)
    assert ns(1) in state.left_for_a_person and not state.rolled_back


def test_at_most_the_cap_of_stuck_boxes_go_back_in_one_pass():
    kube = Kube({ns(i): OLD for i in range(1, 7)})
    s = settings(ready_within_s=60, max_rollbacks_per_pass=2, stop_after_failures=100)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    for i in range(1, 6):
        kube.wake(ns(i), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert len(state.stuck) == 5
    for i in range(1, 6):
        kube.sts[ns(i)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert len(state.rolled_back) == 2 and len(state.stuck) == 3
    state = rollout_pass(kube, kube.sts, s, state, 260)
    assert len(state.rolled_back) == 4


def test_a_stopped_rollout_still_moves_stuck_boxes_back_and_a_paused_one_doesnt():
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = _stuck_after_move(kube, s, ns(1))
    assert state.stopped == ns(1)
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    paused = rollout_pass(
        kube, kube.sts, settings(ready_within_s=60, stop_after_failures=1, paused=True), state, 200
    )
    assert paused.stuck == {ns(1)}  # hands off while paused
    state = rollout_pass(kube, kube.sts, s, paused, 260)
    assert state.rolled_back == {ns(1)} and state.stopped == ns(1)


def test_a_box_moved_back_that_doesnt_come_ready_there_either_is_not_moved_again(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings(ready_within_s=60)
    state = _stuck_after_move(kube, s, ns(1))
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert state.rolled_back == {ns(1)}
    kube.wake(ns(1), ready=False)  # on the old image now, and still not ready
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, state, 300)
    state = rollout_pass(kube, kube.sts, s, state, 400)
    assert state.rollback_failed == {ns(1)}
    alerts = [
        r.message
        for r in caplog.records
        if "didn't come ready on their old image either" in r.message
    ]
    assert len(alerts) == 1
    kube.updated.clear()
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    rollout_pass(kube, kube.sts, s, state, 500)
    assert ns(1) not in kube.updated  # no ping-pong


def test_critical_moves_stuck_boxes_back_too_and_pages_once(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = critical(ready_within_s=60)
    state = _stuck_after_move(kube, s, ns(1))
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert state.rolled_back == {ns(1)}
    assert (
        sum("boxes stuck on a critical update were moved back" in r.message for r in caplog.records)
        == 1
    )


def test_no_room_is_a_capacity_pause_not_a_failure(caplog):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.box_image_rollout import Health

    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(4)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    no_room = Health(frozenset({ns(1)}), frozenset(), frozenset(), 20, no_room=frozenset({ns(1)}))
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, state, 20, no_room)
    assert state.capacity == {ns(1)}
    # Past its wait: not a failure, not stuck, not counted, and nothing more moves.
    kube.sts[ns(4)]["spec"]["replicas"] = 0
    state = rollout_pass(
        kube,
        kube.sts,
        s,
        state,
        100,
        Health(frozenset({ns(1)}), frozenset(), frozenset(), 95, no_room=frozenset({ns(1)})),
    )
    assert ns(1) not in state.failed and not state.stuck and state.failures == 0
    assert ns(4) not in kube.updated and state.movable == frozenset()
    assert sum("paused for room" in r.message for r in caplog.records) == 1
    # Core found room (its retry started it): the pause ends, and moves go on.
    kube.wake(ns(1), ready=True)
    state = rollout_pass(
        kube, kube.sts, s, state, 200, Health(frozenset({ns(1)}), frozenset(), frozenset(), 195)
    )
    assert not state.capacity and ns(4) in kube.updated


def test_each_box_s_image_before_its_move_is_saved_before_the_write():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    seen: list[dict] = []
    unsaved: list[
        str
    ] = []  # checked outside the write: an assert inside it would be caught as a failed write
    write = kube.update_image

    def checked(namespace, image, sts=None):  # type: ignore[no-untyped-def]
        if not seen or namespace not in seen[-1]:
            unsaved.append(namespace)
        return write(namespace, image, sts)

    kube.update_image = checked  # type: ignore[method-assign]
    s = settings(before_moves=lambda state: seen.append(dict(state.previous)))
    rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert sorted(kube.updated) == [ns(1), ns(2)]
    assert unsaved == [], "moved before where it came from was saved"
    assert seen[-1] == {ns(1): OLD, ns(2): OLD}


def test_a_stuck_box_woken_between_the_read_and_the_write_is_not_moved_back():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=60)
    state = _stuck_after_move(kube, s, ns(1))
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    read = kube.statefulset
    reads = {"n": 0}

    def woken_on_the_second_read(namespace):  # type: ignore[no-untyped-def]
        sts = read(namespace)
        if namespace == ns(1):
            reads["n"] += 1
            if reads["n"] == 2 and sts is not None:
                sts["spec"]["replicas"] = 1  # a wake just before the write
        return sts

    kube.statefulset = woken_on_the_second_read  # type: ignore[method-assign]
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert ns(1) in state.stuck and not state.rolled_back
    assert kube.sts[ns(1)]["spec"]["template"]["spec"]["containers"][0]["image"] == NEW


def test_a_move_back_whose_write_fails_is_tried_again_at_the_next_pass():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=60)
    state = _stuck_after_move(kube, s, ns(1))
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    write = kube.update_image
    fail = {"once": True}

    def flaky(namespace, image, sts=None):  # type: ignore[no-untyped-def]
        if image == OLD and fail["once"]:
            fail["once"] = False
            raise OSError("timeout")
        return write(namespace, image, sts)

    kube.update_image = flaky  # type: ignore[method-assign]
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert ns(1) in state.stuck
    state = rollout_pass(kube, kube.sts, s, state, 260)
    assert state.rolled_back == {ns(1)}


def test_the_failed_rollback_alert_is_said_once_however_many_passes(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings(ready_within_s=60, stop_after_failures=100)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    for box in (ns(1), ns(2)):
        kube.wake(box, ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    for box in (ns(1), ns(2)):
        kube.sts[box]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 200)
    caplog.set_level("ERROR")
    for box in (ns(1), ns(2)):
        kube.wake(box, ready=False)
    for now in range(300, 1500, 60):
        state = rollout_pass(kube, kube.sts, s, state, now)
    assert state.rollback_failed == {ns(1), ns(2)}
    assert (
        sum("didn't come ready on their old image either" in r.message for r in caplog.records) == 1
    )


def test_boxes_held_back_are_never_moved_by_core_s_held_wakes_or_the_backlog():
    """QA: `move_first` and `drain_backlog` sent a moved-back box forward again."""
    from switch_hosted_controller.box_image_rollout import drain_backlog, move_first

    kube = Kube({ns(1): OLD, ns(2): OLD, ns(3): OLD})
    state = Rollout(image=NEW, rolled_back={ns(1)}, rollback_failed={ns(2)}, press_held={ns(3)})
    s = critical()
    assert move_first(kube, state, s, [ns(1), ns(2), ns(3)], 0) == 0
    state.backlog = [ns(1), ns(2), ns(3)]
    assert drain_backlog(kube, state, s, 0) == 0
    assert kube.updated == []


def test_the_capacity_pause_holds_through_core_s_retries_until_the_box_is_ready():
    """QA: a retry clears the box's error for a moment; the pause must not end then."""
    from switch_hosted_controller.box_image_rollout import Health

    kube = Kube({ns(1): OLD, ns(2): OLD}, awake={ns(2)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    room = Health(frozenset({ns(1)}), frozenset(), frozenset(), 20, no_room=frozenset({ns(1)}))
    state = rollout_pass(kube, kube.sts, s, state, 20, room)
    assert state.capacity == {ns(1)}
    kube.sts[ns(2)]["spec"]["replicas"] = 0
    # Core retried: no error for a moment, and the box still not up.
    retried = Health(frozenset({ns(1)}), frozenset(), frozenset(), 80)
    state = rollout_pass(kube, kube.sts, s, state, 80, retried)
    assert state.capacity == {ns(1)} and ns(2) not in kube.updated


def test_every_box_failing_in_one_pass_is_queued_for_its_rollback():
    """Petr: `_check_wakes` stopped at the first failure past the threshold, so a stopped rollout queued one stuck
    box a pass and skipped the rest of the boxes."""
    kube = Kube({ns(i): OLD for i in range(1, 7)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    for i in range(1, 7):
        kube.wake(ns(i), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.stopped is not None
    assert state.stuck == {ns(i) for i in range(1, 7)}  # all six in one pass, not one


def test_boxes_failing_after_the_stop_are_all_queued_in_one_pass_too():
    kube = Kube({ns(i): OLD for i in range(1, 7)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.stopped == ns(1)
    for i in range(2, 7):
        kube.wake(ns(i), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 110)
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert {ns(i) for i in range(2, 7)} <= state.stuck | state.rolled_back


def test_the_boxes_a_pass_moves_have_where_they_came_from_saved_even_behind_awake_ones():
    """Petr: the previous images were saved for the first boxes in the pass's order, awake ones included, while
    the moves went to asleep boxes further down, which then had nothing to go back to."""
    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(1), ns(2)})
    s = settings(max_moves_per_pass=2)
    state = Rollout(image=NEW, awake_movable=frozenset({ns(1), ns(2)}), baseline_done=True)
    state = rollout_pass(kube, kube.sts, s, state, 0)
    assert sorted(kube.updated) == [ns(3), ns(4)]
    assert state.previous == {ns(3): OLD, ns(4): OLD}


def test_a_box_core_no_longer_names_as_waiting_for_room_lets_the_pause_end():
    """QA's repro: a no-room box put back to sleep and never started again (Core gave up its retries, or nothing
    starts it) must not hold the capacity pause for good. Once Core stops naming it, other boxes move again."""
    from switch_hosted_controller.box_image_rollout import Health

    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(4)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    room = Health(
        frozenset({ns(1)}),
        frozenset(),
        frozenset(),
        20,
        no_room=frozenset({ns(1)}),
        says_no_room=True,
    )
    state = rollout_pass(kube, kube.sts, s, state, 20, room)
    assert state.capacity == {ns(1)}
    # Back asleep, never started again; ns(4) is free to move but the pause holds it.
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    kube.sts[ns(4)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 100, Health(**{**room.__dict__, "at": 95}))
    assert state.capacity == {ns(1)} and ns(4) not in kube.updated
    # Core no longer names it (it gave up and warned, or nothing is starting it): the pause ends, moves go on.
    gone = Health(frozenset({ns(1)}), frozenset(), frozenset(), 195, says_no_room=True)
    state = rollout_pass(kube, kube.sts, s, state, 200, gone)
    assert not state.capacity and ns(4) in kube.updated
    assert ns(1) not in state.failed and not state.stuck


def test_a_core_that_does_not_say_no_room_never_ends_the_pause_by_silence():
    from switch_hosted_controller.box_image_rollout import Health

    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(4)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(
        kube,
        kube.sts,
        s,
        state,
        20,
        Health(
            frozenset({ns(1)}),
            frozenset(),
            frozenset(),
            20,
            no_room=frozenset({ns(1)}),
            says_no_room=True,
        ),
    )
    kube.sts[ns(4)]["spec"]["replicas"] = 0
    state = rollout_pass(
        kube, kube.sts, s, state, 100, Health(frozenset({ns(1)}), frozenset(), frozenset(), 95)
    )
    assert state.capacity == {ns(1)} and ns(4) not in kube.updated


def test_a_stop_then_resume_leaves_a_box_moved_back_off_the_target():
    """QA: the rollout stops on a box's failure, that box is moved back, and a resume moves the others but never it."""
    kube = Kube({ns(i): OLD for i in range(1, 4)}, awake={ns(3)})
    s = settings(ready_within_s=60, stop_after_failures=1)
    state = _stuck_after_move(kube, s, ns(1))
    assert state.stopped == ns(1) and state.stuck == {ns(1)}
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert state.rolled_back == {ns(1)}
    kube.updated.clear()
    kube.sts[ns(3)]["spec"]["replicas"] = 0
    resumed = settings(ready_within_s=60, stop_after_failures=1, resume="go")
    state = rollout_pass(kube, kube.sts, resumed, state, 300)
    assert state.stopped is None
    assert ns(3) in kube.updated and ns(1) not in kube.updated and ns(1) not in state.movable
    assert kube.sts[ns(1)]["spec"]["template"]["spec"]["containers"][0]["image"] == OLD


def test_a_box_moved_back_that_wakes_then_falls_asleep_unready_is_a_failed_rollback():
    """QA: the asleep path of the watch on the old image (awake, never ready, then back asleep) marks it failed."""
    from switch_hosted_controller.box_image_rollout import ASLEEP_FAILURE_AFTER_S

    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings(ready_within_s=600)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 700)
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 800)
    assert state.rolled_back == {ns(1)}
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 900)
    assert state.rollback_watch[ns(1)] == 900
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 900 + ASLEEP_FAILURE_AFTER_S)
    assert state.rollback_failed == {ns(1)} and ns(1) not in state.rollback_watch


def test_a_second_failed_rollback_in_a_later_pass_does_not_raise_the_alert_again(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings(ready_within_s=60, stop_after_failures=100)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    for box in (ns(1), ns(2)):
        kube.wake(box, ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    for box in (ns(1), ns(2)):
        kube.sts[box]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 200)
    assert state.rolled_back == {ns(1), ns(2)}
    caplog.set_level("ERROR")
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 300)
    state = rollout_pass(kube, kube.sts, s, state, 400)
    assert state.rollback_failed == {ns(1)}
    # A later pass: the second box's rollback fails too.
    kube.wake(ns(2), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 500)
    state = rollout_pass(kube, kube.sts, s, state, 600)
    assert state.rollback_failed == {ns(1), ns(2)}
    assert (
        sum("didn't come ready on their old image either" in r.message for r in caplog.records) == 1
    )


def test_a_failed_press_counts_once_per_box_and_once_per_owner():
    from switch_hosted_controller.box_image_rollout import note_moved_back

    s = settings(stop_after_failures=3)
    state = Rollout(image=NEW)
    assert not note_moved_back(state, ns(1), s, owner="k1-alice")
    assert not note_moved_back(state, ns(1), s, owner="k1-alice")  # the same box again
    assert not note_moved_back(state, ns(2), s, owner="k1-alice")  # the same owner's other box
    assert state.failures == 1 and state.uncounted == {ns(1), ns(2)}
    assert not note_moved_back(state, ns(3), s, owner="k1-bob")
    assert note_moved_back(state, ns(4), s)  # owner unknown: counts
    assert state.stopped == ns(4) and state.stop_reason == "failures" and not state.update_open
    assert state.press_held == {ns(1), ns(2), ns(3), ns(4)}


def test_failed_presses_and_failed_wakes_add_up_to_the_stop():
    from switch_hosted_controller.box_image_rollout import note_moved_back

    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60, stop_after_failures=2)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert not note_moved_back(state, ns(4), s)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.stopped == ns(1) and state.failures == 2

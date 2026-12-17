from __future__ import annotations

import copy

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
            "canary": frozenset({ns(1)}),
            "soak_s": 0,
            # These tests go on readiness: the canary's need for Core's word has tests of its own.
            "canary_needs_core": False,
            **over,
        }
    )


def test_canary_first_then_everyone_else_once_it_came_ready():
    kube = Kube({ns(i): OLD for i in range(1, 22)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated == [ns(1)]
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert kube.updated == [ns(1)]  # waits for the canary to come ready
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 20)
    # Every other box goes in the same pass.
    assert sorted(kube.updated) == sorted(kube.sts)


def test_an_awake_box_is_never_moved():
    kube = Kube({ns(1): OLD}, awake={ns(1)})
    rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated == []


def test_a_box_on_a_dropped_digest_moves_first_whatever_the_stage():
    kube = Kube({ns(1): OLD, ns(2): DROPPED, ns(3): OLD})
    rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    assert kube.updated[0] == ns(2)


def test_a_box_that_doesn_t_come_ready_after_its_wake_stops_the_rollout(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    caplog.set_level("ERROR")
    state = rollout_pass(kube, kube.sts, s, state, 30)  # first seen awake: its clock starts
    assert state.stopped is None
    state = rollout_pass(kube, kube.sts, s, state, 100)
    assert state.stopped == ns(1)
    assert any("didn't come ready" in r.message for r in caplog.records)
    rollout_pass(kube, kube.sts, s, state, 200)
    assert kube.updated == [ns(1)]


def test_a_late_wake_gets_its_full_wait_from_the_wake():
    """Woken briefly, asleep again before it was due, then woken hours later: timed from that wake, not the move."""
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60)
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
    s = settings(ready_within_s=60, canary=frozenset(), stop_after_failures=1)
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
    s = settings(ready_within_s=60, canary=frozenset(), stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert ns(1) not in state.moved
    state = rollout_pass(kube, kube.sts, s, state, 61)
    assert state.stopped == ns(1)
    assert (state.failures, state.checked) == (1, 1)


def test_a_box_ready_when_the_operator_starts_isn_t_counted_again():
    kube = Kube({ns(1): NEW, ns(2): NEW}, awake={ns(1), ns(2)})
    kube.wake(ns(1))
    kube.wake(ns(2))
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(image=NEW), 0)
    assert state.checked == 0 and state.proven == {ns(1), ns(2)}


def test_a_box_core_stops_after_its_start_failed_counts_as_a_failure():
    """Seen awake and never ready for three minutes, then asleep again (Core gave up on its start): a failure, not a
    box quietly done."""
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=900, canary=frozenset(), stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 60)
    state = rollout_pass(kube, kube.sts, s, state, 240)
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, s, state, 300)
    assert ns(1) in state.failed and state.stopped == ns(1)


def test_a_box_asleep_again_soon_after_its_wake_is_checked_at_the_next_one():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(ready_within_s=900, canary=frozenset())
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 60)
    state = rollout_pass(kube, kube.sts, s, state, 120)
    kube.sts[ns(1)]["spec"]["replicas"] = 0  # a minute awake: someone paused it, say
    state = rollout_pass(kube, kube.sts, s, state, 180)
    assert not state.failed and state.stopped is None and ns(1) not in state.checks


def test_a_moved_box_still_asleep_past_the_wait_counts_as_done():
    """Nobody woke the canary: once its patch has applied and it has slept past the wait, the next stage goes."""
    kube = Kube({ns(i): OLD for i in range(1, 12)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert kube.updated == [ns(1)]
    state = rollout_pass(kube, kube.sts, s, state, 30)
    assert kube.updated == [ns(1)]
    state = rollout_pass(kube, kube.sts, s, state, 61)
    assert state.moved[ns(1)].ready
    # The canary only slept: it proved nothing, so the rest still waits for it to run the new image once.
    assert kube.updated == [ns(1)]
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 90)
    assert len(kube.updated) == 11  # then the other 10 together


def test_without_a_canary_everyone_goes_with_the_dropped_boxes():
    """Dropped images never hold a stage up: with no canary, the dropped box and everyone else go in one pass."""
    kube = Kube({ns(i): OLD for i in range(1, 11)} | {ns(11): DROPPED})
    rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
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
    """The canary never sleeps, so it can never be moved, and the rollout waits on it: one alert says so."""
    kube = Kube({ns(1): OLD, ns(2): OLD}, awake={ns(1)})
    s = settings(ready_within_s=60)
    caplog.set_level("ERROR")
    state = Rollout()
    for now in (0, 60, 121, 200, 300):
        state = rollout_pass(kube, kube.sts, s, state, now)
    assert kube.updated == []
    assert len([r for r in caplog.records if "stalled" in r.message]) == 1


def test_a_new_target_starts_over():
    kube = Kube({ns(1): OLD})
    state = Rollout(image=OLD, stopped=ns(1))
    rollout_pass(kube, kube.sts, settings(), state, 0)
    assert kube.updated == [ns(1)]


def test_a_wake_between_the_read_and_the_patch_skips_the_box_this_pass():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    kube.woken_between = ns(1)
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset({ns(1), ns(2)})), Rollout(), 0)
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
    assert summary["stage"] == "canary"
    assert summary["blocked"] == []
    assert _counts(summary, "canary") == {"moved": 1, "waiting_to_wake": 1, "ready": 0}
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 20)
    summary = rollout_summary(state, paused=False)
    assert summary["stage"] == "rest"
    assert _counts(summary, "canary") == {"moved": 1, "waiting_to_wake": 0, "ready": 1}
    assert _counts(summary, "rest") == {"moved": 20, "waiting_to_wake": 20, "ready": 0}
    for n in kube.updated[1:]:
        kube.wake(n)
    state = rollout_pass(kube, kube.sts, settings(), state, 40)
    assert rollout_summary(state, paused=False)["stage"] == "done"
    assert set(rollout_summary(state, paused=False)["boxes"]) == {
        "dropped",
        "canary",
        "rest",
    }  # `critical` only for a critical update


def test_summary_dropped_stage_and_idle_with_no_boxes():
    kube = Kube({ns(2): DROPPED, ns(3): OLD})
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    # No canary: the dropped box and everyone else move together, without waiting for each other.
    assert _counts(rollout_summary(state, False), "dropped")["moved"] == 1
    assert _counts(rollout_summary(state, False), "rest")["moved"] == 1
    kube = Kube({ns(2): DROPPED}, awake={ns(2)})
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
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
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 30)
    summary = rollout_summary(state, False)
    assert _counts(summary, "canary") == {"moved": 1, "waiting_to_wake": 0, "ready": 0}
    state = rollout_pass(kube, kube.sts, s, state, 100)
    summary = rollout_summary(state, False)
    assert summary["blocked"] == ["stopped_box_not_ready"]
    assert summary["stage"] == "canary"


def test_summary_blocked_when_no_box_is_asleep_to_move():
    kube = Kube({ns(i): OLD for i in range(1, 4)}, awake={ns(i) for i in range(1, 4)})
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    summary = rollout_summary(state, False)
    assert summary["stage"] == "rest"
    assert summary["blocked"] == ["no_boxes_asleep"]


def test_summary_blocked_waiting_on_canaries_that_only_slept():
    kube = Kube({ns(i): OLD for i in range(1, 12)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    state = rollout_pass(kube, kube.sts, s, state, 61)
    summary = rollout_summary(state, False)
    assert summary["stage"] == "canary"
    assert summary["blocked"] == ["waiting_on_canaries"]
    assert _counts(summary, "canary") == {"moved": 1, "waiting_to_wake": 1, "ready": 0}


def test_summary_after_a_restart_names_the_latest_stage_moved():
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    state.stage = None  # as read back from the saved progress
    assert rollout_summary(state, paused=True)["stage"] == "canary"


# --- Urgency: critical skips the stages; high and low go canaries, then everyone. ---


def critical(**over):  # type: ignore[no-untyped-def]
    return settings(urgency="critical", **over)


def test_critical_moves_every_asleep_box_at_once_canaries_or_not():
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
    s = critical(ready_within_s=60)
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


def test_a_critical_update_while_boxes_wait_between_stages_takes_them_all():
    """Louis's case: boxes went quiet fast but waited behind the canary. Raising the urgency to critical for the same
    image moves every asleep box on the next pass, without waiting for the canary."""
    kube = Kube({ns(i): OLD for i in range(1, 8)})
    state = rollout_pass(kube, kube.sts, settings(urgency="high"), Rollout(), 0)
    assert kube.updated == [ns(1)]
    state = rollout_pass(kube, kube.sts, settings(urgency="high"), state, 10)
    assert kube.updated == [ns(1)]  # the others wait for the canary
    state = rollout_pass(kube, kube.sts, critical(), state, 20)
    assert sorted(kube.updated) == sorted(kube.sts)


def test_high_and_low_both_go_canaries_then_everyone():
    for urgency in ("high", "low"):
        kube = Kube({ns(i): OLD for i in range(1, 12)})
        state = rollout_pass(kube, kube.sts, settings(urgency=urgency), Rollout(), 0)
        assert kube.updated == [ns(1)], urgency
        kube.wake(ns(1))
        rollout_pass(kube, kube.sts, settings(urgency=urgency), state, 10)
        assert sorted(kube.updated) == sorted(kube.sts), urgency


def test_movable_names_only_the_boxes_whose_turn_has_come():
    """What the operator tells Core it would move now: while the canary is unproven, the canary only (plus any box on
    a dropped image), never the boxes waiting behind it."""
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED}, awake={ns(1), ns(2), ns(9)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert state.movable == frozenset({ns(9), ns(1)})
    kube.sts[ns(1)]["spec"]["replicas"] = 0  # the canary falls asleep and moves
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert ns(1) in kube.updated
    state = rollout_pass(kube, kube.sts, settings(), state, 15)
    assert state.movable == frozenset(
        {ns(9)}
    )  # waiting for the canary to come ready: dropped boxes only
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 20)
    # Now the rest: the awake ones are movable for Core to put to sleep, the asleep ones moved this pass.
    assert state.movable == frozenset({ns(9), ns(2), ns(3), ns(4), ns(5)})
    assert {ns(3), ns(4), ns(5)} <= set(kube.updated)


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


# --- No waiting between moves: once the canary gate is passed, each box moves the first pass it's asleep. ---


def test_a_box_that_falls_asleep_later_moves_without_waiting_for_the_others_to_wake():
    kube = Kube({ns(i): OLD for i in range(1, 8)}, awake={ns(3), ns(4)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated == [ns(1)]
    assert state.blocked is None and state.stage == "canary"  # the canary is still within its wait
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 20)
    assert sorted(kube.updated) == sorted({ns(1), ns(2), ns(5), ns(6), ns(7)})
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
    for n in kube.updated[1:]:
        kube.wake(n)
    state = rollout_pass(kube, kube.sts, settings(), state, 50)
    assert state.stage == "done"


def test_canaries_move_with_the_dropped_boxes_without_waiting_for_them():
    kube = Kube({ns(1): OLD, ns(2): OLD, ns(9): DROPPED})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated == [ns(1), ns(9)]  # canaries first
    assert state.moved[ns(9)].stage == "dropped" and state.moved[ns(1)].stage == "canary"
    assert state.movable == frozenset({ns(9), ns(1)})


def test_a_canary_that_falls_asleep_later_moves_at_once():
    kube = Kube({ns(1): OLD, ns(2): OLD, ns(3): OLD}, awake={ns(2)})
    s = settings(canary=frozenset({ns(1), ns(2)}))
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert kube.updated == [ns(1)]
    kube.sts[ns(2)]["spec"]["replicas"] = 0
    rollout_pass(kube, kube.sts, s, state, 10)
    assert kube.updated == [ns(1), ns(2)]  # not held for the first canary to wake


def test_without_canaries_everyone_moves_at_once_awake_ones_movable():
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED}, awake={ns(4)})
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    assert kube.updated[0] == ns(9)
    assert sorted(kube.updated) == sorted(set(kube.sts) - {ns(4)})
    assert state.movable == frozenset(kube.sts)
    assert {m.stage for m in state.moved.values()} == {"dropped", "rest"}


def test_canaries_configured_but_gone_hold_no_one_up():
    kube = Kube({ns(i): OLD for i in range(2, 5)})
    rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert sorted(kube.updated) == sorted(kube.sts)


def test_movable_is_everyone_behind_once_the_gate_is_passed():
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED}, awake={ns(1), ns(2), ns(9)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert state.movable == frozenset({ns(9), ns(1)})
    assert state.blocked == "no_boxes_asleep"  # the canary is awake, so nothing can move
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    state = rollout_pass(kube, kube.sts, settings(), state, 15)
    assert state.movable == frozenset({ns(9)})
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 20)
    assert state.movable == frozenset({ns(9), ns(2), ns(3), ns(4), ns(5)})
    assert {ns(3), ns(4), ns(5)} <= set(kube.updated)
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
    s = settings(canary=frozenset(), ready_within_s=60)
    caplog.set_level("ERROR")
    state = Rollout()
    for now in (0, 60, 121, 200, 300):
        state = rollout_pass(kube, kube.sts, s, state, now)
    assert kube.updated == []
    assert rollout_summary(state, False)["blocked"] == ["no_boxes_asleep"]
    assert sum("stalled" in r.message for r in caplog.records) == 1


def test_a_new_target_starts_over_with_the_canary_gate():
    newer = "registry.example/box@sha256:" + "4" * 64
    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(3)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert ns(2) in kube.updated
    for n in (ns(1), ns(2), ns(4)):
        kube.sts[n]["spec"]["replicas"] = 0
    kube.updated.clear()
    s = settings(image=newer, allowed=frozenset({OLD, NEW}))
    state = rollout_pass(kube, kube.sts, s, state, 20)
    assert state.image == newer
    assert kube.updated == [ns(1)]  # the canary has to prove the newer image too
    assert state.stage == "canary"


def test_a_box_left_waiting_by_an_older_operator_holds_no_one_up():
    """Progress saved mid-stage by an operator that waited between stages: a box it moved that hasn't woken yet no
    longer holds the others back once the canary is proven."""
    kube = Kube({ns(1): NEW, ns(2): NEW, ns(3): OLD}, awake={ns(1)})
    kube.wake(ns(1))
    state = Rollout(image=NEW, moved={ns(2): Moved(ns(2), "rest", 0)})
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert kube.updated == [ns(3)]
    assert state.stage == "rest"


# --- A pass that can't read everything: decided for what it could read, never an empty movable list. ---


def test_one_box_s_failed_read_leaves_the_others_decided_and_never_takes_it_for_gone(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(canary=frozenset())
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
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    assert state.movable == {ns(1), ns(2)}

    def broken(namespace):  # type: ignore[no-untyped-def]
        raise OSError("cluster away")

    kube.statefulset = broken  # type: ignore[method-assign]
    with pytest.raises(PassFailed):
        rollout_pass(kube, kube.sts, settings(canary=frozenset()), state, 10)
    assert state.movable == {ns(1), ns(2)}


def test_a_box_the_first_read_found_awake_isn_t_read_again():
    kube = Kube({ns(i): OLD for i in range(1, 5)}, awake={ns(1), ns(2), ns(3)})
    reads: list[str] = []
    read = kube.statefulset

    def counted(namespace):  # type: ignore[no-untyped-def]
        reads.append(namespace)
        return read(namespace)

    kube.statefulset = counted  # type: ignore[method-assign]
    rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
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
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    assert sorted(state.moved) == [ns(1), ns(3)]
    assert "Box not moved to the target image (OSError)" in caplog.text


def test_moves_are_summed_up_in_one_line_per_pass(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 6)} | {ns(9): DROPPED})
    caplog.set_level("INFO")
    rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    lines = [r for r in caplog.records if r.levelname == "INFO" and "moved" in r.message]
    assert [r.message for r in lines] == [
        "Box image update pass moved 6 box(es) to the target image: dropped=1 rest=5"
    ]


# --- Health: ready for the soak without a break, and Core's word where it gives one. ---


def _health(asked, healthy=(), not_healthy=(), at=0.0):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.box_image_rollout import Health

    return Health(frozenset(asked), frozenset(healthy), frozenset(not_healthy), at)


def test_a_canary_proves_the_image_only_after_the_soak_without_a_break():
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(soak_s=300, ready_within_s=900)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 60)
    state = rollout_pass(kube, kube.sts, s, state, 300)
    assert kube.updated == [ns(1)] and not state.canary_passed
    kube.wake(ns(1), ready=False)  # a break: the soak starts again
    state = rollout_pass(kube, kube.sts, s, state, 360)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 420)
    state = rollout_pass(kube, kube.sts, s, state, 700)
    assert kube.updated == [ns(1)]
    state = rollout_pass(kube, kube.sts, s, state, 720)
    assert state.canary_passed and len(kube.updated) == 4


def test_a_crash_loop_that_flashes_ready_never_proves_the_image_and_fails():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=300, ready_within_s=600)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    now = 0
    for i in range(20):
        now += 60
        kube.wake(ns(1), ready=bool(i % 2))
        state = rollout_pass(kube, kube.sts, s, state, now)
        if state.stopped:
            break
    assert state.stopped == ns(1) and not state.canary_passed
    assert now <= 60 + 600 + 300 + 60


def test_core_saying_not_healthy_keeps_a_ready_box_unproven_until_it_fails():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60, ready_within_s=600)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    assert state.ask == {ns(1)}
    for now in range(70, 611, 60):
        state = rollout_pass(
            kube, kube.sts, s, state, now, _health([ns(1)], not_healthy=[ns(1)], at=now)
        )
        assert not state.canary_passed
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
    assert not state.canary_passed
    state = rollout_pass(kube, kube.sts, s, state, 90, _health([ns(1)], healthy=[ns(1)], at=85))
    assert state.canary_passed


def test_a_box_core_can_t_say_for_or_a_stale_answer_goes_on_readiness_and_the_soak():
    for health in (_health([ns(1)], at=80), _health([], at=-1000)):
        kube = Kube({ns(1): OLD, ns(2): OLD})
        s = settings(soak_s=60)
        state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
        kube.wake(ns(1))
        state = rollout_pass(kube, kube.sts, s, state, 10)
        state = rollout_pass(kube, kube.sts, s, state, 80, health)
        assert state.canary_passed


def test_a_brand_new_canary_made_on_the_target_soaks_before_it_proves_anything():
    kube = Kube({ns(1): NEW, ns(2): OLD}, awake={ns(1)})
    kube.wake(ns(1))
    s = settings(soak_s=300)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert not state.canary_passed and kube.updated == []
    state = rollout_pass(kube, kube.sts, s, state, 300)
    assert state.canary_passed and kube.updated == [ns(2)]


# --- The stop threshold: several failed wakes, or a share of those checked; a canary's at once. ---


def _fail_wake(kube, state, s, box, now):  # type: ignore[no-untyped-def]
    kube.wake(box, ready=False)
    state = rollout_pass(kube, kube.sts, s, state, now)
    return rollout_pass(kube, kube.sts, s, state, now + s.ready_within_s + 1)


def test_the_rollout_stops_at_the_third_failed_wake_by_default(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): NEW for i in range(1, 10)})
    s = settings(ready_within_s=60, canary=frozenset())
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
    s = settings(ready_within_s=60, canary=frozenset())
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW, checked=250), 0)
    for i, box in enumerate((ns(1), ns(2), ns(3), ns(4)), start=1):
        state = _fail_wake(kube, state, s, box, 100 * i)
        assert state.stopped is None, i  # 4 of 254 is under ceil(2% of 254) = 6
    state = _fail_wake(kube, state, s, ns(5), 500)
    assert state.stopped is None
    state = _fail_wake(kube, state, s, ns(6), 600)
    assert (state.failures, state.checked) == (6, 256) and state.stopped == ns(6)


def test_a_canary_s_failed_wake_stops_the_rollout_at_once():
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60, urgency="critical", stop_after_failures=100)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    state = _fail_wake(kube, state, s, ns(1), 100)
    assert state.stopped == ns(1) and state.stop_reason == "canary"


def test_a_new_resume_word_lifts_the_stop_once(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 6)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    state = _fail_wake(kube, state, s, ns(1), 100)
    assert state.stopped == ns(1)
    caplog.set_level("WARNING")
    resumed = settings(ready_within_s=60, resume="fixed-1")
    kube.sts[ns(1)]["spec"]["replicas"] = 0
    state = rollout_pass(kube, kube.sts, resumed, state, 300)
    assert state.stopped is None and (state.failures, state.checked) == (0, 0)
    assert "resumed by rollout.resume" in caplog.text
    # The canary is checked again at its next wake: this time it comes ready, and the rest go.
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, resumed, state, 400)
    assert state.canary_passed and len(kube.updated) == 5
    # The same word doesn't lift a later stop.
    for i, box in enumerate((ns(2), ns(3), ns(4)), start=5):
        state = _fail_wake(kube, state, resumed, box, 100 * i)
    assert state.stopped == ns(4)
    state = rollout_pass(kube, kube.sts, resumed, state, 900)
    assert state.stopped == ns(4)


# --- The canary gate: a canary asleep on the target is woken, a long wait pages, missing canaries are said. ---


def test_a_canary_moved_and_left_asleep_is_named_for_core_to_wake():
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings(soak_s=0)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    state = rollout_pass(kube, kube.sts, s, state, 30)
    assert state.wake == {ns(1)}  # moved, asleep on the target
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 60)
    assert state.wake == frozenset()  # awake: being checked
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 120)
    assert state.canary_passed and state.wake == frozenset()


def test_a_gate_held_over_half_an_hour_pages_once(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(1, 4)})
    s = settings()
    caplog.set_level("ERROR")
    state = Rollout()
    for now in range(0, 3 * 1800, 60):
        state = rollout_pass(kube, kube.sts, s, state, now)
    alerts = [r.message for r in caplog.records if "the canary gate has held" in r.message]
    assert alerts == [
        "Box operator ALERT: the canary gate has held the box image rollout for 31 minutes: canaries asleep on"
        " the target=1, being checked=0, still to move=0"
    ]
    assert not any("stalled" in r.message for r in caplog.records)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 9000)
    assert state.gate_since is None and not state.gate_alerted


def test_configured_canaries_that_aren_t_live_are_said_and_none_live_pages(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): OLD for i in range(2, 5)})
    caplog.set_level("WARNING")
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset({ns(1), ns(2)})), Rollout(), 0)
    assert "1 of 2 configured canary box(es) aren't live" in caplog.text
    kube = Kube({ns(i): OLD for i in range(2, 5)})
    caplog.clear()
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    state = rollout_pass(kube, kube.sts, settings(), state, 60)
    alerts = [r for r in caplog.records if "no configured canary box is live" in r.message]
    assert len(alerts) == 1 and alerts[0].levelname == "ERROR"


def test_boxes_on_a_dropped_image_all_awake_never_stall_the_gate(caplog):  # type: ignore[no-untyped-def]
    """The canary is moved and waiting; boxes on a dropped image are busy. They hold no one up, so no stall alert
    (the gate's own alert covers the wait)."""
    kube = Kube({ns(1): OLD, ns(2): OLD, ns(8): DROPPED, ns(9): DROPPED}, awake={ns(8), ns(9)})
    s = settings(ready_within_s=60)
    caplog.set_level("ERROR")
    state = Rollout()
    for now in (0, 60, 121, 200, 300):
        state = rollout_pass(kube, kube.sts, s, state, now)
    assert not any("stalled" in r.message for r in caplog.records)
    assert state.movable == {ns(8), ns(9)}


def test_boxes_on_images_left_off_allowed_images_moving_ahead_of_the_canary_are_said_once(caplog):  # type: ignore[no-untyped-def]
    """An update published on top of another with the last target left off `allowed_images`: every box on it would
    skip the canary. Moving them is right for an image dropped as bad, so it's said, once, not refused."""
    kube = Kube({ns(1): OLD, ns(9): OLD} | {ns(i): DROPPED for i in range(2, 6)})
    caplog.set_level("WARNING")
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    rollout_pass(kube, kube.sts, settings(), state, 60)
    lines = [r.message for r in caplog.records if "not in allowed_images" in r.message]
    assert lines == [
        "Box image update: 4 box(es) run images not in allowed_images (333333333333); they move now, before a"
        " canary proves the target. If one of those images is still good (the last target, say), add it to"
        " allowed_images."
    ]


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
    s = settings(ready_within_s=60, canary=frozenset())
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
    s = settings(ready_within_s=60, canary=frozenset(), stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80, _health_ran([ns(1)], [ns(1)], 50))
    assert state.stopped == ns(1) and state.failures == 1


def test_without_core_s_word_every_failure_counts_as_before():
    kube = Kube({ns(1): NEW, ns(2): NEW})
    s = settings(ready_within_s=60, canary=frozenset(), stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80)
    assert state.stopped == ns(1)


def test_a_resume_keeps_known_failing_boxes_failed_but_checks_the_canary_again(caplog):  # type: ignore[no-untyped-def]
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


# --- A speed limit on moves per pass, so a pass stays short when the gate opens on a large fleet. ---


def test_at_most_the_cap_moves_in_one_pass_canaries_first():
    kube = Kube({ns(i): OLD for i in range(1, 1001)} | {ns(2000): DROPPED})
    s = settings(urgency="low", max_moves_per_pass=150, canary=frozenset({ns(999)}))
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    assert kube.updated[0] == ns(999)  # the canary before anyone
    kube.wake(ns(999))
    state = rollout_pass(kube, kube.sts, s, state, 60)
    assert len(kube.updated) == 2 + 150  # canary, dropped box, then the cap
    state = rollout_pass(kube, kube.sts, s, state, 120)
    assert len(kube.updated) == 2 + 300
    assert len(state.movable) == 1001 - 152  # every box still behind stays movable


def test_the_cap_defaults_to_150_and_a_canary_needs_core_by_default():
    from switch_hosted_controller.box_image_rollout import RolloutSettings

    defaults = RolloutSettings(image=NEW, allowed=frozenset())
    assert defaults.max_moves_per_pass == 150 and defaults.canary_needs_core


# --- A canary proves the image only on Core's word that it's healthy. ---


def test_a_canary_with_no_word_from_core_stays_unproven_and_the_gate_alert_fires(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60, ready_within_s=300, canary_needs_core=True)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    caplog.set_level("ERROR")
    for now in range(60, 2400, 60):
        state = rollout_pass(kube, kube.sts, s, state, now)  # no Core answer at all
    assert not state.canary_passed and state.stopped is None
    assert kube.updated == [ns(1)]
    assert any("the canary gate has held" in r.message for r in caplog.records)
    # Core answers: healthy. The gate opens.
    state = rollout_pass(kube, kube.sts, s, state, 2400, _health([ns(1)], healthy=[ns(1)], at=2390))
    assert state.canary_passed and ns(2) in kube.updated


def test_a_canary_core_can_t_say_for_stays_unproven_too():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60, canary_needs_core=True)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80, _health([ns(1)], at=75))
    assert not state.canary_passed


def test_other_boxes_still_go_on_readiness_when_core_can_t_say():
    kube = Kube({ns(1): NEW, ns(2): NEW})
    s = settings(soak_s=60, canary=frozenset())
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(2))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80)
    assert ns(2) in state.proven


def test_with_canary_needs_core_off_a_canary_goes_on_readiness_and_the_soak():
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60, canary_needs_core=False)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80)
    assert state.canary_passed


# --- One owner can't stop the rollout alone: at most one counted failure per owner. ---


def _health_owned(asked, owners, at):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.box_image_rollout import Health

    return Health(
        frozenset(asked), frozenset(), frozenset(), at, frozenset(asked), True, dict(owners)
    )


def test_failures_count_at_most_once_per_owner():
    kube = Kube({ns(i): NEW for i in range(1, 8)})
    s = settings(ready_within_s=60, canary=frozenset())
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
    s = settings(ready_within_s=60, canary=frozenset())
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    for i, box in enumerate((ns(1), ns(2), ns(3)), start=1):
        state = _fail_wake(kube, state, s, box, 100 * i)
    assert state.stopped == ns(3)


# --- A hold and a resume make a new generation, which Core uses to start every box's clock again. ---


def test_a_stop_and_resume_between_passes_makes_a_new_generation():
    kube = Kube({ns(i): NEW for i in range(1, 4)})
    s = settings(ready_within_s=60, canary=frozenset(), stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    state = _fail_wake(kube, state, s, ns(1), 100)
    assert state.stopped == ns(1) and state.generation == 0
    state = rollout_pass(
        kube, kube.sts, settings(ready_within_s=60, canary=frozenset(), resume="go"), state, 200
    )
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
    s = settings(ready_within_s=60, canary=frozenset(), stop_after_failures=1)
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    state = rollout_pass(kube, kube.sts, s, state, 80, _health_ran([ns(1)], [], 50, never_ran=[]))
    assert state.stopped == ns(1) and state.failures == 1


def test_the_stop_alert_names_exactly_the_boxes_counted_since_the_last_resume(caplog):  # type: ignore[no-untyped-def]
    kube = Kube({ns(i): NEW for i in range(1, 9)})
    s = settings(ready_within_s=60, canary=frozenset())
    state = rollout_pass(kube, kube.sts, s, Rollout(image=NEW), 0)
    for i, box in enumerate((ns(1), ns(2), ns(3)), start=1):
        state = _fail_wake(kube, state, s, box, 100 * i)
    assert state.stopped == ns(3)
    resumed = settings(ready_within_s=60, canary=frozenset(), resume="r")
    state = rollout_pass(kube, kube.sts, resumed, state, 500)
    caplog.set_level("ERROR")
    for i, box in enumerate((ns(4), ns(5), ns(6)), start=6):
        state = _fail_wake(kube, state, resumed, box, 100 * i)
    alert = [r.message for r in caplog.records if "rollout stopped" in r.message][-1]
    assert "failures=3" in alert and f"boxes={ns(4)},{ns(5)},{ns(6)} " in alert


def test_under_the_cap_boxes_core_put_to_sleep_go_right_after_the_canaries():
    """Boxes awake and movable at the last pass and asleep now were most likely put to sleep by Core for this update:
    they move before boxes on a dropped image and the rest, so they wake on the new image soon."""
    kube = Kube({ns(i): OLD for i in range(1, 40)} | {ns(90): DROPPED}, awake={ns(30), ns(31)})
    s = settings(canary=frozenset(), max_moves_per_pass=2)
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


# --- Stacked updates: a box behind on any critical update is handled as critical, without the canary gate. ---

NEWER = "registry.example/box@sha256:" + "4" * 64


def test_critical_then_low_a_box_behind_on_both_skips_the_gate_one_on_the_first_waits():
    """Update 1 (NEW) was critical; update 2 (NEWER) is low. A box still on OLD is behind on the critical one: it
    moves at once, gate or not. A box already on update 1 takes update 2 as low: it waits for the canary."""
    kube = Kube({ns(1): NEW, ns(2): OLD, ns(3): NEW, ns(4): OLD})
    state = Rollout(image=NEW, urgency="critical")
    s = settings(image=NEWER, allowed=frozenset({OLD, NEW}), urgency="low")
    state = rollout_pass(kube, kube.sts, s, state, 0)
    assert state.history == [(NEW, "critical")]
    assert sorted(kube.updated) == [
        ns(1),
        ns(2),
        ns(4),
    ]  # the canary, and both boxes behind on the critical
    assert state.moved[ns(2)].stage == "critical"
    assert ns(3) not in kube.updated  # on update 1: low, behind the canary


def test_low_then_low_keeps_the_gate_for_everyone():
    kube = Kube({ns(1): NEW, ns(2): OLD, ns(3): NEW})
    state = Rollout(image=NEW, urgency="low")
    s = settings(image=NEWER, allowed=frozenset({OLD, NEW}), urgency="low")
    rollout_pass(kube, kube.sts, s, state, 0)
    assert kube.updated == [ns(1)]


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
    state = rollout_pass(
        kube, kube.sts, settings(canary=frozenset(), max_moves_per_pass=150), Rollout(), 0
    )
    assert len(kube.updated) == 150 and state.backlog == []


def test_a_canary_whose_read_fails_keeps_the_gate_shut():
    """A transient read error on the canary never opens the gate: nobody else moves, and nobody else is movable."""
    kube = Kube({ns(i): OLD for i in range(1, 6)})
    read = kube.statefulset

    def flaky(namespace):  # type: ignore[no-untyped-def]
        if namespace == ns(1):
            raise OSError("timeout")
        return read(namespace)

    kube.statefulset = flaky  # type: ignore[method-assign]
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated == []
    assert state.movable == frozenset() and not state.canaries_passed


def test_a_ready_box_core_says_is_unhealthy_that_goes_back_to_sleep_fails():
    """Ready containers but a controller that never connects: Core stops it before `ready_within_s`. Back asleep
    without ever being proven, it fails rather than being dropped."""
    kube = Kube({ns(1): OLD, ns(2): OLD})
    s = settings(soak_s=60, ready_within_s=900)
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


def test_pausing_stopping_or_going_critical_drops_the_canary_wake_and_the_questions():
    kube = Kube({ns(1): OLD, ns(2): OLD, ns(3): OLD})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    state = rollout_pass(kube, kube.sts, settings(), state, 30)
    assert state.wake == {ns(1)} and state.gate_since is not None
    paused = rollout_pass(kube, kube.sts, settings(paused=True), state, 60)
    assert paused.wake == frozenset() and paused.ask == frozenset() and paused.backlog == []
    state = rollout_pass(kube, kube.sts, settings(), paused, 90)
    assert state.wake == {ns(1)}
    critical = rollout_pass(kube, kube.sts, settings(urgency="critical"), state, 120)
    assert (
        critical.wake == frozenset() and critical.gate_since is None and not critical.gate_alerted
    )

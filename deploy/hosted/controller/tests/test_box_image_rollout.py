from __future__ import annotations

import copy

from switch_hosted_controller.box_image_rollout import (
    Rollout,
    RolloutSettings,
    rollout_pass,
    rollout_summary,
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
        **{"image": NEW, "allowed": frozenset({OLD}), "canary": frozenset({ns(1)}), **over}
    )


def test_canary_first_then_a_tenth_then_the_rest_each_after_the_last_came_ready():
    kube = Kube({ns(i): OLD for i in range(1, 22)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    assert kube.updated == [ns(1)]
    state = rollout_pass(kube, kube.sts, settings(), state, 10)
    assert kube.updated == [ns(1)]  # waits for the canary to come ready
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, settings(), state, 20)
    assert len(kube.updated) == 1 + 2  # a tenth of the other 20
    for n in kube.updated[1:]:
        kube.wake(n)
    state = rollout_pass(kube, kube.sts, settings(), state, 30)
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
    """Asleep for hours after the move, then woken: timed from the wake, not the move."""
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    s = settings(ready_within_s=60)
    state = rollout_pass(kube, kube.sts, s, Rollout(), 0)
    kube.wake(ns(1), ready=False)
    state = rollout_pass(kube, kube.sts, s, state, 10)
    kube.sts[ns(1)]["spec"]["replicas"] = 0  # back asleep before it was due
    state.moved[ns(1)].ready = False
    state = rollout_pass(kube, kube.sts, s, state, 5000)
    assert state.stopped is None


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
    # The canary only slept: it proved nothing, so the 10% still waits for it to run the new image once.
    assert kube.updated == [ns(1)]
    kube.wake(ns(1))
    state = rollout_pass(kube, kube.sts, s, state, 90)
    assert len(kube.updated) == 2  # the 10% of the other 10


def test_without_a_canary_the_tenth_goes_after_the_dropped_boxes():
    kube = Kube({ns(i): OLD for i in range(1, 11)})
    rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    assert len(kube.updated) == 1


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


def test_paused_moves_nothing():
    kube = Kube({ns(1): OLD})
    rollout_pass(kube, kube.sts, settings(paused=True), Rollout(), 0)
    assert kube.updated == []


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


def test_the_patch_carries_the_version_it_was_read_at():
    sts = {
        "metadata": {"resourceVersion": "41"},
        "spec": {
            "replicas": 0,
            "template": {"spec": {"containers": [{"name": "box", "image": OLD}]}},
        },
    }
    assert image_patch(sts, NEW)["metadata"] == {"resourceVersion": "41"}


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
    assert summary["stage"] == "ten_percent"
    assert _counts(summary, "canary") == {"moved": 1, "waiting_to_wake": 0, "ready": 1}
    assert _counts(summary, "ten_percent") == {"moved": 2, "waiting_to_wake": 2, "ready": 0}
    for n in kube.updated[1:]:
        kube.wake(n)
    state = rollout_pass(kube, kube.sts, settings(), state, 30)
    summary = rollout_summary(state, paused=False)
    assert summary["stage"] == "rest"
    assert _counts(summary, "ten_percent")["ready"] == 2
    assert _counts(summary, "rest") == {"moved": 18, "waiting_to_wake": 18, "ready": 0}
    for n in kube.updated[3:]:
        kube.wake(n)
    state = rollout_pass(kube, kube.sts, settings(), state, 40)
    assert rollout_summary(state, paused=False)["stage"] == "done"
    assert set(rollout_summary(state, paused=False)["boxes"]) == {
        "dropped",
        "canary",
        "ten_percent",
        "rest",
    }


def test_summary_dropped_stage_and_idle_with_no_boxes():
    kube = Kube({ns(2): DROPPED, ns(3): OLD})
    state = rollout_pass(kube, kube.sts, settings(canary=frozenset()), Rollout(), 0)
    # The dropped box moved; the tenth went in the same pass (dropped never waits).
    assert _counts(rollout_summary(state, False), "dropped")["moved"] == 1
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
    assert summary["stage"] == "ten_percent"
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


def test_summary_after_a_restart_names_the_latest_batch_moved():
    kube = Kube({ns(i): OLD for i in range(1, 5)})
    state = rollout_pass(kube, kube.sts, settings(), Rollout(), 0)
    state.stage = None  # as read back from the saved progress
    assert rollout_summary(state, paused=True)["stage"] == "canary"

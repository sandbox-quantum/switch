"""A box start's cluster steps: read from the box pod's status, sent once with
the observation that first reports the box running, durations only."""

import json
from datetime import UTC, datetime

from switch_hosted_controller.box_scaler import CoreRefused, RoomSignal, reconcile_once
from switch_hosted_controller.start_steps import STEPS, StartStepWatch, pod_steps

M = "11111111-1111-1111-1111-111111111111"
NS = "agents-user-b"
CANARY = "CANARY-pod-node-image"
T = 1_800_000_000.0  # a wall-clock second


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(T + seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pod(**overrides) -> dict:
    pod = {
        "metadata": {"name": "box-0", "creationTimestamp": _iso(1), "namespace": CANARY},
        "spec": {"nodeName": CANARY},
        "status": {
            "conditions": [
                {"type": "PodScheduled", "status": "True", "lastTransitionTime": _iso(3)},
                {"type": "Initialized", "status": "True", "lastTransitionTime": _iso(6)},
                {"type": "ContainersReady", "status": "True", "lastTransitionTime": _iso(14)},
                {"type": "Ready", "status": "True", "lastTransitionTime": _iso(15)},
            ],
            "containerStatuses": [
                {"name": "starter", "state": {"running": {"startedAt": _iso(4)}}},
                {
                    "name": "box",
                    "image": CANARY,
                    "state": {"running": {"startedAt": _iso(12)}},
                },
            ],
            "message": CANARY,
        },
    }
    pod.update(overrides)
    return pod


def test_each_step_from_the_pods_status_and_the_scale_time():
    assert pod_steps(_pod(), T + 0.5) == {
        "scaled_to_pod_created": 0.5,
        "pod_created_to_scheduled": 2.0,
        "scheduled_to_initialized": 3.0,
        "initialized_to_started": 6.0,
        "started_to_ready": 3.0,
    }


def test_nothing_but_the_fixed_steps_and_numbers_leaves():
    steps = pod_steps(_pod(), T)
    assert set(steps) <= set(STEPS)
    assert all(isinstance(v, float) for v in steps.values())
    assert CANARY not in json.dumps(steps)


def test_a_step_with_an_end_missing_is_left_out_not_guessed():
    pod = _pod()
    pod["status"]["conditions"] = [
        c for c in pod["status"]["conditions"] if c["type"] != "Initialized"
    ]
    steps = pod_steps(pod, None)  # no scale time: a scaler restart, or a box it didn't scale
    assert set(steps) == {"pod_created_to_scheduled", "started_to_ready"}


def test_a_condition_not_true_doesnt_count():
    pod = _pod()
    pod["status"]["conditions"][3]["status"] = "False"
    assert "started_to_ready" not in pod_steps(pod, T)


def test_rounding_reads_as_zero_and_nonsense_is_dropped():
    # Scaled 0.6 s after the pod's whole-second creation time: rounding, 0.
    assert pod_steps(_pod(), T + 1.6)["scaled_to_pod_created"] == 0.0
    # Scaled 3 s after: not rounding, a stale pod; left out.
    assert "scaled_to_pod_created" not in pod_steps(_pod(), T + 4)
    late = _pod()
    late["status"]["conditions"][3]["lastTransitionTime"] = _iso(12 + 3601)
    assert "started_to_ready" not in pod_steps(late, T)
    bad = _pod()
    bad["metadata"]["creationTimestamp"] = CANARY
    assert "scaled_to_pod_created" not in pod_steps(bad, T)


def test_the_watch_sends_once_and_only_for_a_box_it_saw_start():
    watch = StartStepWatch(wall=lambda: T + 0.5)
    read = []

    def pods():
        read.append(1)
        return [_pod()]

    assert watch.take(M, pods) is None and read == []  # never seen starting: not even read
    watch.scaled(M)
    watch.starting(M)  # still starting: the scale time is kept
    steps = watch.take(M, pods)
    assert steps is not None and steps["scaled_to_pod_created"] == 0.5
    assert watch.take(M, pods) is None  # once
    watch.starting(M)
    assert "scaled_to_pod_created" not in (watch.take(M, pods) or {})
    watch.starting(M)
    watch.forget(M)
    assert watch.take(M, pods) is None


class Kube:
    def __init__(self):
        self.replicas, self.ready, self.pod_reads = 0, 0, 0

    def scale(self, ns):
        return self.replicas, self.ready

    def set_replicas(self, ns, n):
        self.replicas = n

    def box_pods(self, ns):
        self.pod_reads += 1
        return [_pod()]


class Core:
    def __init__(self, refuse_steps=False):
        self.seen = []
        self.refuse_steps = refuse_steps

    def machines(self):
        return [{"machine_id": M, "desired_state": "running", "revision": 3, "state": "ready"}]

    def observe(self, machine_id, state, revision, error=None, **fields):
        if "start_steps" in fields and self.refuse_steps:
            raise CoreRefused("/observation", 422, "refused")
        self.seen.append((state, fields))


def test_a_wake_sends_its_steps_with_the_first_running_observation():
    kube, core, watch = Kube(), Core(), StartStepWatch(wall=lambda: T + 0.5)
    reconcile_once(core, kube, {M: NS}, start_steps=watch)  # scaled up
    kube.ready = 1
    reconcile_once(core, kube, {M: NS}, start_steps=watch)  # running
    reconcile_once(core, kube, {M: NS}, start_steps=watch)  # running again
    assert core.seen[0] == ("provisioning", {})
    assert core.seen[1][0] == "running"
    assert set(core.seen[1][1]["start_steps"]) == set(STEPS)
    assert core.seen[2] == ("running", {})
    assert kube.pod_reads == 1


def test_a_box_already_running_sends_no_steps_and_reads_no_pod():
    kube, core = Kube(), Core()
    kube.replicas = kube.ready = 1
    reconcile_once(core, kube, {M: NS}, start_steps=StartStepWatch())
    assert core.seen == [("running", {})]
    assert kube.pod_reads == 0


def test_an_older_core_refusing_the_field_still_gets_running_and_isnt_asked_again():
    kube, core = Kube(), Core(refuse_steps=True)
    watch, signal = StartStepWatch(), RoomSignal(clock=lambda: 0.0)
    reconcile_once(core, kube, {M: NS}, start_steps=watch, steps_signal=signal)
    kube.ready = 1
    reconcile_once(core, kube, {M: NS}, start_steps=watch, steps_signal=signal)
    assert core.seen[-1] == ("running", {})
    assert not signal.allowed()


def test_the_split_box_is_timed_by_its_agents_container():
    pod = _pod()
    pod["status"]["containerStatuses"] = [
        {"name": "controller", "state": {"running": {"startedAt": _iso(8)}}},
        {"name": "agents", "state": {"running": {"startedAt": _iso(12)}}},
    ]
    assert pod_steps(pod, T)["initialized_to_started"] == 6.0

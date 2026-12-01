"""Nudging a running box whose starter waits, so the kubelet shows it its code
and proxy login at once: one annotation, a time, bounded retries."""

import pytest

from switch_hosted_controller import box_scaler
from switch_hosted_controller.box_scaler import NUDGE_ANNOTATION, KubeApi, reconcile_once
from switch_hosted_controller.starter_nudge import EVERY_S, MOST, StarterNudge
from switch_hosted_controller.workers_main import Workers

M = "11111111-1111-1111-1111-111111111111"
NS = "agents-user-b"


class Kube:
    def __init__(self, fail=False):
        self.nudged: list[tuple[str, int]] = []
        self.fail = fail

    def nudge_box(self, namespace, stamp):
        if self.fail:
            raise RuntimeError("refused")
        self.nudged.append((namespace, stamp))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_nudged_at_once_then_every_ten_seconds_then_no_more():
    kube, clock = Kube(), Clock()
    nudge = StarterNudge(kube, clock=clock, wall=lambda: 1_800_000_000 + clock.t)
    assert nudge.waiting(M, NS) is True
    assert nudge.waiting(M, NS) is False  # not due yet
    for _ in range(20):
        clock.t += EVERY_S
        nudge.waiting(M, NS)
    assert len(kube.nudged) == MOST
    assert all(ns == NS and isinstance(stamp, int) for ns, stamp in kube.nudged)
    stamps = [stamp for _, stamp in kube.nudged]
    assert stamps == sorted(set(stamps))  # each one changes the pod
    nudge.done(M)
    assert nudge.waiting(M, NS) is True  # a later wait starts afresh


def test_a_failed_nudge_is_logged_by_type_and_never_raises(caplog):
    nudge = StarterNudge(Kube(fail=True))
    assert nudge.waiting(M, NS) is False
    assert "could not nudge its waiting box (RuntimeError)" in caplog.text


class Api(KubeApi):
    def __init__(self):
        self.calls = []

    def _call(self, method, path, body=None, timeout=20):
        self.calls.append((method, path, body))
        return {}


def test_the_patch_sets_one_annotation_on_box_0_and_nothing_else():
    api = Api()
    api.nudge_box(NS, 1_800_000_000)
    assert api.calls == [
        (
            "PATCH",
            f"/api/v1/namespaces/{NS}/pods/box-0",
            {"metadata": {"annotations": {NUDGE_ANNOTATION: "1800000000"}}},
        )
    ]


@pytest.mark.parametrize("namespace", ["kube-system", "agents-user-", "switch-hosted"])
def test_never_outside_a_box_namespace(namespace):
    with pytest.raises(ValueError):
        Api().nudge_box(namespace, 1)


@pytest.mark.parametrize("stamp", [0, -1, True, "1", 1.5])
def test_the_value_is_a_positive_whole_number(stamp):
    with pytest.raises(ValueError):
        Api().nudge_box(NS, stamp)


class ScalerKube(Kube):
    def __init__(self, waiting=True, ready=0):
        super().__init__()
        self.waiting, self.ready = waiting, ready

    def scale(self, ns):
        return 1, self.ready

    def set_replicas(self, ns, n):
        raise AssertionError("no scaling here")

    def box_pods(self, ns):
        state = {"running": {}} if self.waiting else {"terminated": {"exitCode": 0}}
        return [
            {
                "metadata": {"name": "box-0"},
                "status": {
                    "phase": "Pending",
                    "initContainerStatuses": [{"name": box_scaler.STARTER, "state": state}],
                },
            }
        ]


class Codes:
    def __init__(self):
        self.asked = []

    def starter_waiting(self, machine_id, namespace):
        self.asked.append(machine_id)

    def stuck(self, *a):
        return False

    def ready(self, *a):
        pass


class Core:
    def machines(self):
        return [{"machine_id": M, "desired_state": "running", "revision": 3, "state": "ready"}]

    def observe(self, *a, **k):
        pass


def test_the_scaler_nudges_a_box_whose_starter_waits_and_stops_once_it_is_up():
    kube, codes, clock = ScalerKube(), Codes(), Clock()
    nudge = StarterNudge(kube, clock=clock)
    reconcile_once(Core(), kube, {M: NS}, codes=codes, nudge=nudge, room_since={})
    assert codes.asked == [M] and len(kube.nudged) == 1
    kube.waiting, kube.ready = False, 1
    clock.t += EVERY_S
    reconcile_once(Core(), kube, {M: NS}, codes=codes, nudge=nudge, room_since={})
    assert len(kube.nudged) == 1


def test_without_a_nudge_nothing_is_patched():
    kube = ScalerKube()
    reconcile_once(Core(), kube, {M: NS}, codes=Codes(), room_since={})
    assert kube.nudged == []


def test_the_workers_nudge_only_when_switched_on(tmp_path):
    env = {"SWITCH_HOSTED_WORKERS_SCALER": "1"}
    off = Workers(Core(), ScalerKube(), lambda: {}, env)
    on = Workers(Core(), ScalerKube(), lambda: {}, {**env, "SWITCH_SCALER_NUDGE": "1"})
    assert off._nudge is None and isinstance(on._nudge, StarterNudge)

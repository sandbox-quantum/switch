"""The box operator runs the update pass: its `rollout:` settings, the live boxes it passes, its progress kept between
passes, and an error in it never stopping a claim."""

from __future__ import annotations

import pytest

from switch_hosted_controller.box_image_rollout import Rollout
from switch_hosted_controller.box_operator import (
    ROLLOUT_RECHECK_S,
    BoxOperator,
    ConfigError,
    RolloutConfig,
)
from tests.test_box_operator import CA, SETTINGS, FakeCore, FakeKube, cfg

TARGET = "registry.example/hosted-agents-box@sha256:" + "a" * 64
OLD = "registry.example/hosted-agents-box@sha256:" + "b" * 64
BOX_A = "agents-user-k1-0123456789abcdef"
BOX_B = "agents-user-k1-fedcba9876543210"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class RolloutKube:
    """Each box's `box` StatefulSet, asleep on the old image, and the images written."""

    def __init__(self, boxes: list[str]) -> None:
        self.sts = {
            ns: {
                "metadata": {"resourceVersion": "1"},
                "spec": {"replicas": 0, "template": {"spec": {"containers": [{"image": OLD}]}}},
                "status": {},
            }
            for ns in boxes
        }
        self.written: list[tuple[str, str]] = []
        self.reads = 0

    def statefulset(self, namespace: str) -> dict | None:
        self.reads += 1
        return self.sts.get(namespace)

    def update_image(self, namespace: str, image: str, sts: dict | None = None) -> None:
        self.written.append((namespace, image))
        self.sts[namespace]["spec"]["template"]["spec"]["containers"][0]["image"] = image


def operator(kube: FakeKube, rollout_kube, clock: Clock, **config) -> BoxOperator:  # type: ignore[no-untyped-def]
    return BoxOperator(
        FakeCore(),
        kube,
        cfg(allowed_images=[OLD], **config),
        clock=clock,
        rollout_kube=rollout_kube,
    )


def test_the_rollout_block_is_read_and_checked() -> None:
    assert cfg().rollout == RolloutConfig()
    read = cfg(rollout={"paused": True, "canary": [BOX_A], "ready_within_s": 600}).rollout
    assert (read.paused, read.canary, read.ready_within_s) == (True, frozenset([BOX_A]), 600.0)
    for bad in (
        {"paused": "yes"},
        {"canary": ["not-a-box"]},
        {"canary": [BOX_A, BOX_A]},
        {"ready_within_s": 5},
        {"ready_within_s": True},
        {"target": TARGET},
        [],
    ):
        with pytest.raises(ConfigError):
            cfg(rollout=bad)


def test_each_round_runs_the_pass_over_the_live_boxes_at_most_once_a_minute() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"canary": [BOX_A]})
    op.run_once()
    # The canary first, on its own.
    assert rollout_kube.written == [(BOX_A, TARGET)]
    reads = rollout_kube.reads
    op.run_once()
    assert rollout_kube.reads == reads  # not again within the minute
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert rollout_kube.reads > reads
    # Progress is kept: the canary isn't moved twice, and nothing else moves until it comes ready.
    assert rollout_kube.written == [(BOX_A, TARGET)]


def test_a_retired_box_is_left_alone() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    kube.read_list("box-removals")
    kube.lists["box-removals"] = {BOX_B: "m-b"}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    operator(kube, rollout_kube, Clock()).run_once()
    assert [ns for ns, _ in rollout_kube.written] == [BOX_A]


def test_paused_moves_nothing() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    operator(kube, rollout_kube, Clock(), rollout={"paused": True}).run_once()
    assert rollout_kube.written == []


def test_an_error_in_the_pass_never_stops_a_claim(caplog) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}

    class Broken(RolloutKube):
        def statefulset(self, namespace: str) -> dict | None:
            raise OSError("cluster away")

    op = operator(kube, Broken([BOX_A]), Clock())
    op.run_once()  # claims as usual
    assert "Box image update pass not run (OSError)." in caplog.text
    assert isinstance(op._rollout, Rollout)


def test_without_its_kube_there_is_no_pass() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    BoxOperator(FakeCore(), kube, cfg()).run_once()  # nothing to call; nothing raised
    assert CA and SETTINGS

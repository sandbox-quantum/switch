"""The box operator runs the update pass: its `rollout:` settings, the live boxes it passes, its progress kept between
passes, and an error in it never stopping a claim."""

from __future__ import annotations

import pytest
from test_box_operator import CA, SETTINGS, FakeCore, FakeKube, cfg

from switch_hosted_controller.box_image_rollout import Rollout
from switch_hosted_controller.box_operator import (
    ROLLOUT_RECHECK_S,
    BoxOperator,
    ConfigError,
    RolloutConfig,
)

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
    assert "Box image update pass not run (PassFailed); 1 in a row." in caplog.text
    assert isinstance(op._rollout, Rollout)


def test_a_failed_pass_keeps_the_last_movable_boxes_and_repeated_failures_alert(caplog) -> None:  # type: ignore[no-untyped-def]
    """Core is never told an empty movable list for a pass that didn't run, and five failed passes in a row page."""
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1  # the canary is awake: movable, not moved
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"canary": [BOX_A]})
    op.run_once()
    assert op._core.reports[-1]["rollout_movable"] == [BOX_A]
    good = op._core.reports[-1]["rollout"]

    def broken(namespace: str) -> dict | None:
        raise OSError("cluster away")

    rollout_kube.statefulset = broken  # type: ignore[method-assign]
    caplog.set_level("WARNING")
    for _ in range(6):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
        assert op._core.reports[-1]["rollout_movable"] == [BOX_A]
        assert op._core.reports[-1]["rollout"] == good
    alerts = [r for r in caplog.records if "the box image update pass keeps failing" in r.message]
    assert len(alerts) == 1 and alerts[0].levelname == "ERROR"
    del rollout_kube.statefulset
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert op._rollout_failed_passes == 0
    assert "runs again after 6 failed passes" in caplog.text


def test_without_its_kube_there_is_no_pass() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    BoxOperator(FakeCore(), kube, cfg()).run_once()  # nothing to call; nothing raised
    assert CA and SETTINGS


def test_a_restarted_operator_carries_on_where_the_last_one_left_off() -> None:
    """Progress is saved in the home namespace (`box-rollout`), never on a box: a new operator reads it back, so
    it neither moves the canary again nor moves anyone else before the canary comes ready."""
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    first = operator(kube, rollout_kube, Clock(), rollout={"canary": [BOX_A], "soak_s": 0})
    first.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]
    saved, version = kube.rollout_saved
    assert BOX_A in saved and TARGET in saved and version == "1"

    # A new operator (a restart): a fresh clock and nothing in memory.
    restarted = operator(kube, rollout_kube, Clock(), rollout={"canary": [BOX_A], "soak_s": 0})
    restarted.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]  # not moved again, and B still waits for it
    assert restarted._rollout.moved[BOX_A].stage == "canary"

    # Without the saved progress, a new operator still holds B: the canary is on the target but hasn't run it
    # yet. Once it has woken and come ready on it, B goes.
    kube_lost = FakeKube()
    kube_lost.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube.written.clear()
    operator(kube_lost, rollout_kube, Clock(), rollout={"canary": [BOX_A], "soak_s": 0}).run_once()
    assert rollout_kube.written == []
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1
    rollout_kube.sts[BOX_A]["status"] = {"readyReplicas": 1}
    kube_ready = FakeKube()
    kube_ready.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    operator(kube_ready, rollout_kube, Clock(), rollout={"canary": [BOX_A], "soak_s": 0}).run_once()
    assert rollout_kube.written == [(BOX_B, TARGET)]


def test_the_time_a_box_has_had_to_come_ready_counts_the_restart_too() -> None:
    from switch_hosted_controller.box_image_rollout import Moved
    from switch_hosted_controller.box_operator import rollout_from_json, rollout_to_json

    state = Rollout(image=TARGET, moved={BOX_A: Moved(BOX_A, "canary", 100.0)})
    text = rollout_to_json(state, now=400.0, wall=10_000.0)  # moved 300s ago
    back = rollout_from_json(text, now=5.0, wall=10_600.0)  # a new clock, 600s later
    assert back.moved[BOX_A].at == 5.0 - 300.0 - 600.0
    assert (back.image, back.moved[BOX_A].stage, back.moved[BOX_A].ready) == (
        TARGET,
        "canary",
        False,
    )


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '{"image": "latest", "stopped": null, "saved_at": 1, "moved": []}',
        '{"image": "", "stopped": "not-a-box", "saved_at": 1, "moved": []}',
        '{"image": "", "stopped": null, "saved_at": 1, "moved": [{"namespace": "x", "stage": "canary", "age_s": 1, "ready": false}]}',
        '{"image": "", "stopped": null, "saved_at": 1, "moved": [], "extra": 1}',
    ],
)
def test_unreadable_progress_holds_the_rollout_until_someone_clears_it(text: str, caplog) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    kube.rollout_saved = (text, "7")
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    op = operator(kube, rollout_kube, clock)
    op.run_once()
    assert (
        "Box operator ALERT: the box image update progress (box-rollout) can't be read"
        in caplog.text
    )
    assert rollout_kube.written == []
    # The unreadable progress is left as it is, for someone to look at.
    assert kube.rollout_saved == (text, "7")
    # Held across a restart too.
    operator(kube, rollout_kube, Clock()).run_once()
    assert rollout_kube.written == []
    # Cleared (deleted): the next pass carries on.
    del kube.rollout_saved
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]
    assert kube.rollout_saved[1] == "1"


def test_progress_written_meanwhile_is_read_again(caplog) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"soak_s": 0})
    op.run_once()
    # Another operator writes meanwhile.
    kube.rollout_saved = (kube.rollout_saved[0], "50")
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1
    rollout_kube.sts[BOX_A]["status"] = {"readyReplicas": 1}
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert "changed meanwhile; reading it again" in caplog.text
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert kube.rollout_saved[1] == "51"


def test_a_rollout_halted_by_a_failed_canary_stays_halted_after_a_restart() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"canary": [BOX_A], "ready_within_s": 600})
    op.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]
    # The canary wakes but never comes ready: past its time from the wake, the rollout stops.
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()  # the wake is seen, and the canary is timed from here
    assert op._rollout.stopped is None
    clock.now += 601 + ROLLOUT_RECHECK_S
    op.run_once()
    assert op._rollout.stopped == BOX_A
    assert BOX_A in kube.rollout_saved[0]

    restarted = operator(
        kube, rollout_kube, Clock(), rollout={"canary": [BOX_A], "ready_within_s": 600}
    )
    restarted.run_once()
    assert restarted._rollout.stopped == BOX_A
    assert rollout_kube.written == [(BOX_A, TARGET)]  # B never moved


def test_each_claim_reports_the_last_pass_s_summary() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    clock = Clock()
    op = operator(kube, RolloutKube([BOX_A, BOX_B]), clock, rollout={"canary": [BOX_A]})
    op.run_once()
    summary = op._core.reports[-1]["rollout"]
    assert summary["image"] == "a" * 12
    assert summary["stage"] == "canary"
    assert summary["blocked"] == []
    assert summary["boxes"]["canary"] == {"moved": 1, "waiting_to_wake": 1, "ready": 0}
    # Nothing in it names a box.
    assert BOX_A not in repr(summary) and BOX_B not in repr(summary)


def test_no_summary_without_a_pass() -> None:
    kube = FakeKube()
    op = operator(kube, None, Clock())
    op.run_once()
    assert "rollout" not in op._core.reports[-1]


def test_the_rollout_urgency_is_read_and_checked() -> None:
    assert cfg().rollout.urgency == "low"
    for urgency in ("critical", "high", "low"):
        assert cfg(rollout={"urgency": urgency}).rollout.urgency == urgency
    for bad in ("urgent", "", None, 1, "CRITICAL"):
        with pytest.raises(ConfigError):
            cfg(rollout={"urgency": bad})


def test_a_critical_rollout_moves_every_asleep_box_in_one_pass_canary_or_not() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    op = operator(kube, rollout_kube, Clock(), rollout={"canary": [BOX_A], "urgency": "critical"})
    op.run_once()
    assert sorted(rollout_kube.written) == sorted([(BOX_A, TARGET), (BOX_B, TARGET)])
    assert op._core.reports[-1]["rollout"]["stage"] == "critical"


def test_each_claim_names_the_boxes_the_pass_would_move_now() -> None:
    """Beside the summary (which names no box), `rollout_movable` lists the boxes whose turn has come, so Core only
    puts those to sleep: while the canary is unproven, B is left be."""
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    op = operator(kube, rollout_kube, Clock(), rollout={"canary": [BOX_A]})
    op.run_once()
    assert op._core.reports[-1]["rollout_movable"] == [BOX_A]
    assert BOX_B not in repr(op._core.reports[-1]["rollout"])


def test_a_saved_rollout_from_before_with_a_tenth_stage_carries_on_as_the_rest() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    operator(kube, rollout_kube, Clock(), rollout={"canary": [BOX_A]}).run_once()
    saved, version = kube.rollout_saved
    assert '"stage":"canary"' in saved
    kube.rollout_saved = (saved.replace('"stage":"canary"', '"stage":"tenth"'), version)
    restarted = operator(kube, rollout_kube, Clock(), rollout={"canary": [BOX_A]})
    restarted.run_once()
    assert not restarted._rollout_held
    assert restarted._rollout.moved[BOX_A].stage == "rest"


def test_a_box_saved_mid_stage_by_an_older_operator_holds_no_one_up() -> None:
    """An older operator moved B in its `tenth` batch and waited for it to wake before moving anyone else. Its saved
    progress still loads, and with the canary proven, C moves at once instead of waiting for B."""
    box_c = "agents-user-k1-00000000000000cc"
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B, "m-c": box_c}
    rollout_kube = RolloutKube([BOX_A, BOX_B, box_c])
    canary = rollout_kube.sts[BOX_A]
    canary["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    canary["spec"]["replicas"], canary["status"] = 1, {"readyReplicas": 1}
    rollout_kube.sts[BOX_B]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    entry = '{{"age_s":10,"namespace":"{}","ready":{},"stage":"{}"}}'
    moved = ",".join([entry.format(BOX_A, "true", "canary"), entry.format(BOX_B, "false", "tenth")])
    kube.rollout_saved = (
        f'{{"image":"{TARGET}","moved":[{moved}],"saved_at":0,"stopped":null}}',
        "1",
    )
    op = operator(kube, rollout_kube, Clock(), rollout={"canary": [BOX_A], "soak_s": 0})
    op.run_once()
    assert not op._rollout_held
    assert op._rollout.moved[BOX_B].stage == "rest"
    assert rollout_kube.written == [(box_c, TARGET)]
    assert op._core.reports[-1]["rollout"]["stage"] == "rest"


def test_the_soak_is_read_and_checked() -> None:
    assert cfg().rollout.soak_s == 300.0
    assert cfg(rollout={"ready_within_s": 120}).rollout.soak_s == 60.0
    assert cfg(rollout={"soak_s": 0}).rollout.soak_s == 0.0
    for bad in (-1, 900, 901, True, "5m"):
        with pytest.raises(ConfigError):
            cfg(rollout={"soak_s": bad})


def _awake_ready(rollout_kube: RolloutKube, ns: str) -> None:
    rollout_kube.sts[ns]["spec"]["replicas"] = 1
    rollout_kube.sts[ns]["status"] = {"readyReplicas": 1}


def test_the_operator_asks_core_about_the_boxes_it_checks_and_uses_the_answer() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"canary": [BOX_A], "soak_s": 60})
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": report["check"],
    }
    op.run_once()
    _awake_ready(rollout_kube, BOX_A)
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert op._core.health_asked[-1] == {"image": "a" * 12, "check": [BOX_A]}
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert not op._rollout.canary_passed  # ready, but Core says its controller isn't connected
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": report["check"],
        "not_healthy": [],
    }
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()  # asked again; the answer is for the next pass
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert op._rollout.canary_passed
    assert (BOX_B, TARGET) in rollout_kube.written


def test_a_core_from_before_isn_t_asked_again_for_an_hour_and_readiness_decides(caplog) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"canary": [BOX_A], "soak_s": 60})
    op.run_once()
    _awake_ready(rollout_kube, BOX_A)
    caplog.set_level("INFO")
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert len(op._core.health_asked) == 1
    assert "Core doesn't say how boxes are doing" in caplog.text
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert len(op._core.health_asked) == 1
    assert op._rollout.canary_passed  # the soak alone, as before Core said anything


def test_the_stop_threshold_and_resume_are_read_and_checked() -> None:
    read = cfg().rollout
    assert (read.stop_after_failures, read.stop_failure_share, read.resume) == (3, 0.02, None)
    read = cfg(
        rollout={"stop_after_failures": 5, "stop_failure_share": 0.1, "resume": "2026-12-15.a"}
    ).rollout
    assert (read.stop_after_failures, read.stop_failure_share, read.resume) == (
        5,
        0.1,
        "2026-12-15.a",
    )
    for bad in (
        {"stop_after_failures": 0},
        {"stop_after_failures": 2.5},
        {"stop_after_failures": True},
        {"stop_failure_share": 1.5},
        {"stop_failure_share": -0.1},
        {"resume": ""},
        {"resume": "has space"},
        {"resume": 3},
    ):
        with pytest.raises(ConfigError):
            cfg(rollout=bad)

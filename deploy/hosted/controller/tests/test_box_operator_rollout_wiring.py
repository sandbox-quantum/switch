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
    read = cfg(rollout={"paused": True, "ready_within_s": 600}).rollout
    assert (read.paused, read.ready_within_s, read.ignored) == (True, 600.0, ())
    for bad in (
        {"paused": "yes"},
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
    op = operator(kube, rollout_kube, clock)
    op.run_once()
    # Every asleep box at once: no canary first.
    assert sorted(rollout_kube.written) == [(BOX_A, TARGET), (BOX_B, TARGET)]
    reads = rollout_kube.reads
    op.run_once()
    assert rollout_kube.reads == reads  # not again within the minute
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert rollout_kube.reads > reads
    # Progress is kept: nothing is moved twice.
    assert sorted(rollout_kube.written) == [(BOX_A, TARGET), (BOX_B, TARGET)]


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
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1  # awake: movable, not moved
    rollout_kube.sts[BOX_B]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    clock = Clock()
    op = operator(kube, rollout_kube, clock)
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
    """Progress is saved in the home namespace (`box-rollout`), never on a box: a new operator reads it back, so it
    doesn't move a box again or lose the wakes it was checking."""
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 1  # awake: waits for its next sleep
    first = operator(kube, rollout_kube, Clock(), rollout={"soak_s": 0})
    first.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]
    saved, version = kube.rollout_saved
    assert BOX_A in saved and TARGET in saved and version == "2"  # before the move, then after

    # A new operator (a restart): a fresh clock and nothing in memory.
    restarted = operator(kube, rollout_kube, Clock(), rollout={"soak_s": 0})
    restarted.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]  # not moved again
    assert restarted._rollout.moved[BOX_A].stage == "rest"
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 0  # B falls asleep: it moves
    restarted._rollout_checked = None
    restarted.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET), (BOX_B, TARGET)]


def test_the_time_a_box_has_had_to_come_ready_counts_the_restart_too() -> None:
    from switch_hosted_controller.box_image_rollout import Moved
    from switch_hosted_controller.box_operator import rollout_from_json, rollout_to_json

    state = Rollout(image=TARGET, moved={BOX_A: Moved(BOX_A, "rest", 100.0)})
    text = rollout_to_json(state, now=400.0, wall=10_000.0)  # moved 300s ago
    back = rollout_from_json(text, now=5.0, wall=10_600.0)  # a new clock, 600s later
    assert back.moved[BOX_A].at == 5.0 - 300.0 - 600.0
    assert (back.image, back.moved[BOX_A].stage, back.moved[BOX_A].ready) == (
        TARGET,
        "rest",
        False,
    )
    # Saved by an operator that moved canaries first: a canary is one of the rest now.
    old = text.replace('"stage":"rest"', '"stage":"canary"')
    assert (
        old != text and rollout_from_json(old, now=5.0, wall=10_600.0).moved[BOX_A].stage == "rest"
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
    # Saved twice: where the box came from before its move, then the move.
    assert kube.rollout_saved[1] == "2"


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


def test_a_stopped_rollout_stays_stopped_after_a_restart() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 1  # awake: not moved yet
    clock = Clock()
    rollout = {"ready_within_s": 600, "stop_after_failures": 1}
    op = operator(kube, rollout_kube, clock, rollout=rollout)
    op.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]
    # A wakes but never comes ready: past its time from the wake, the rollout stops.
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()  # the wake is seen, and A is timed from here
    assert op._rollout.stopped is None
    clock.now += 601 + ROLLOUT_RECHECK_S
    op.run_once()
    assert op._rollout.stopped == BOX_A
    assert BOX_A in kube.rollout_saved[0]

    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 0
    restarted = operator(kube, rollout_kube, Clock(), rollout=rollout)
    restarted.run_once()
    assert restarted._rollout.stopped == BOX_A
    assert rollout_kube.written == [(BOX_A, TARGET)]  # B never moved


def test_each_claim_reports_the_last_pass_s_summary() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    clock = Clock()
    op = operator(kube, RolloutKube([BOX_A, BOX_B]), clock)
    op.run_once()
    summary = op._core.reports[-1]["rollout"]
    assert summary["image"] == "a" * 12
    assert summary["stage"] == "rest"
    assert summary["blocked"] == []
    assert summary["boxes"]["rest"] == {"moved": 2, "waiting_to_wake": 2, "ready": 0}
    assert "canary" not in summary["boxes"]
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


def test_a_critical_rollout_moves_every_asleep_box_in_one_pass() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    op = operator(kube, rollout_kube, Clock(), rollout={"urgency": "critical"})
    op.run_once()
    assert sorted(rollout_kube.written) == sorted([(BOX_A, TARGET), (BOX_B, TARGET)])
    assert op._core.reports[-1]["rollout"]["stage"] == "critical"


def test_each_claim_names_the_boxes_the_pass_would_move_now() -> None:
    """Beside the summary (which names no box), `rollout_movable` lists the boxes whose turn has come, so Core only
    puts those to sleep: every box behind on the target, from the first pass."""
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 1  # awake
    op = operator(kube, rollout_kube, Clock())
    op.run_once()
    assert op._core.reports[-1]["rollout_movable"] == [BOX_A, BOX_B]
    assert BOX_B not in repr(op._core.reports[-1]["rollout"])


def test_a_saved_rollout_from_before_with_a_tenth_stage_carries_on_as_the_rest() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    operator(kube, rollout_kube, Clock()).run_once()
    saved, version = kube.rollout_saved
    assert '"stage":"rest"' in saved
    kube.rollout_saved = (saved.replace('"stage":"rest"', '"stage":"tenth"', 1), version)
    restarted = operator(kube, rollout_kube, Clock())
    restarted.run_once()
    assert not restarted._rollout_held
    assert restarted._rollout.moved[BOX_A].stage == "rest"


def test_a_box_saved_mid_stage_by_an_older_operator_holds_no_one_up() -> None:
    """An older operator moved B in its `tenth` batch and waited for it to wake before moving anyone else. Its saved
    progress still loads (its canary is one of the rest now), and C moves at once instead of waiting for B."""
    box_c = "agents-user-k1-00000000000000cc"
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B, "m-c": box_c}
    rollout_kube = RolloutKube([BOX_A, BOX_B, box_c])
    box_a = rollout_kube.sts[BOX_A]
    box_a["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    box_a["spec"]["replicas"], box_a["status"] = 1, {"readyReplicas": 1}
    rollout_kube.sts[BOX_B]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    entry = '{{"age_s":10,"namespace":"{}","ready":{},"stage":"{}"}}'
    moved = ",".join([entry.format(BOX_A, "true", "canary"), entry.format(BOX_B, "false", "tenth")])
    kube.rollout_saved = (
        f'{{"image":"{TARGET}","moved":[{moved}],"saved_at":0,"stopped":null}}',
        "1",
    )
    op = operator(kube, rollout_kube, Clock(), rollout={"soak_s": 0})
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
    op = operator(kube, rollout_kube, clock, rollout={"soak_s": 60})
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": report["check"],
    }
    op.run_once()
    _awake_ready(rollout_kube, BOX_A)
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert op._core.health_asked[-1] == {
        "image": "a" * 12,
        "check": [BOX_A],
        "generation": 0,
        "urgency": "low",
    }
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert BOX_A not in op._rollout.proven  # ready, but Core says its controller isn't connected
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": report["check"],
        "not_healthy": [],
    }
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()  # asked again; the answer is for the next pass
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert BOX_A in op._rollout.proven
    assert (BOX_B, TARGET) in rollout_kube.written


def test_a_core_from_before_isn_t_asked_again_for_an_hour_and_readiness_decides(caplog) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    caplog.set_level("INFO")
    op = operator(kube, rollout_kube, clock, rollout={"soak_s": 60})
    op.run_once()  # asked once, to tell Core the generation
    assert op._core.health_asked == [
        {
            "image": "a" * 12,
            "check": [],
            "generation": 0,
            "urgency": "low",
        }
    ]
    assert "Core doesn't say how boxes are doing" in caplog.text
    _awake_ready(rollout_kube, BOX_A)
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert len(op._core.health_asked) == 1
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert len(op._core.health_asked) == 1
    # With a Core from before, readiness and the soak decide.
    assert BOX_A in op._rollout.proven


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


# --- The rest of the progress, in its own key beside `state`, where an operator from before never looks. ---

BOXES = [f"agents-box-k1-00000000000000{i:02x}" for i in range(1, 8)]


def _wake(rollout_kube: RolloutKube, ns: str, ready: bool) -> None:
    rollout_kube.sts[ns]["spec"]["replicas"] = 1
    rollout_kube.sts[ns]["status"] = {"readyReplicas": 1 if ready else 0}


def _old_operator_reads(text: str) -> None:
    """What an operator from before checks of `state`: exactly its four keys, each move exactly its four."""
    import json

    raw = json.loads(text)
    assert set(raw) == {"image", "stopped", "saved_at", "moved"}
    assert all(set(entry) == {"namespace", "stage", "age_s", "ready"} for entry in raw["moved"])


def test_state_keeps_the_shape_an_older_operator_reads_and_the_rest_goes_beside_it() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"soak_s": 0})
    op.run_once()
    _awake_ready(rollout_kube, BOX_A)
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    _old_operator_reads(kube.rollout_saved[0])
    import json

    progress = json.loads(kube.progress_saved)
    assert progress["checked"] == 1 and "canary_passed" not in progress
    assert progress["moved"][BOX_A]["came_ready"] is True


def test_a_restart_takes_presses_again_from_its_first_pass() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 1  # B is busy, so it hasn't moved yet
    clock = Clock()
    op = operator(kube, rollout_kube, clock)
    op.run_once()
    assert op._rollout.update_open
    restarted = operator(kube, rollout_kube, Clock())
    assert not restarted._rollout.update_open  # not before its own first pass
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 0
    restarted.run_once()
    assert restarted._rollout.update_open
    assert (BOX_B, TARGET) in rollout_kube.written


def test_a_new_resume_word_lifts_a_saved_stop_once_across_restarts(caplog) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(
        kube,
        rollout_kube,
        clock,
        rollout={"ready_within_s": 60, "soak_s": 0, "stop_after_failures": 1},
    )
    op.run_once()
    _wake(rollout_kube, BOX_A, False)
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert op._rollout.stopped == BOX_A
    caplog.set_level("WARNING")
    config = {"ready_within_s": 60, "soak_s": 0, "stop_after_failures": 1, "resume": "fixed"}
    resumed = operator(kube, rollout_kube, Clock(), rollout=config)
    resumed.run_once()
    assert resumed._rollout.stopped is None
    assert "resumed by rollout.resume" in caplog.text
    # Restarted again with the same word: it was acted on, and saved as such.
    again = operator(kube, rollout_kube, Clock(), rollout=config)
    again.run_once()
    assert again._rollout.resumed == "fixed"
    assert caplog.text.count("resumed by rollout.resume") == 1


@pytest.mark.parametrize(
    "progress",
    [
        "not json",
        '{"image": "registry.example/other@sha256:' + "c" * 64 + '", "saved_at": 1, "checked": 9}',
        '{"image": "' + TARGET + '", "saved_at": 1, "checked": -1}',
        '{"image": "' + TARGET + '", "saved_at": 1, "failed": ["not-a-box"]}',
    ],
)
def test_progress_beside_the_moves_that_is_off_is_set_aside_never_holding_the_rollout(
    progress: str, caplog
) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    kube.rollout_saved = (f'{{"image":"{TARGET}","moved":[],"saved_at":0,"stopped":null}}', "1")
    kube.progress_saved = progress
    caplog.set_level("WARNING")
    op = operator(kube, rollout_kube, Clock())
    op.run_once()
    assert not op._rollout_held
    assert op._rollout.checked == 0
    assert "progress beside the moves not used" in caplog.text
    assert rollout_kube.written == [(BOX_A, TARGET)]


def test_a_cluster_that_refuses_the_progress_key_still_gets_the_moves_saved(caplog) -> None:  # type: ignore[no-untyped-def]
    from urllib.error import HTTPError

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    write = kube.write_rollout_state

    def refusing(state, resource_version, progress, press_held=None):  # type: ignore[no-untyped-def]
        if progress is not None:
            raise HTTPError("/configmaps", 422, "refused", {}, None)  # type: ignore[arg-type]
        return write(state, resource_version, progress, press_held)

    kube.write_rollout_state = refusing  # type: ignore[method-assign]
    caplog.set_level("WARNING")
    operator(kube, RolloutKube([BOX_A]), Clock()).run_once()
    assert BOX_A in kube.rollout_saved[0] and kube.progress_saved is None
    assert "saving the moves alone for an hour" in caplog.text


def test_the_progress_beside_the_moves_reads_back_with_the_time_away_counted() -> None:
    from switch_hosted_controller.box_image_rollout import Check, Moved
    from switch_hosted_controller.box_operator import progress_from_json, progress_to_json

    state = Rollout(
        image=TARGET,
        moved={
            BOX_A: Moved(BOX_A, "rest", 100.0, woke_at=200.0),
            BOX_B: Moved(BOX_B, "rest", 100.0),
        },
        stopped=BOX_B,
        stop_reason="failures",
        resumed="w1",
        checked=12,
        failures=3,
        failed={BOX_B},
        checks={
            BOX_A: Check(awake_since=200.0, last_awake=390.0, was_ready=True, ready_since=300.0)
        },
        proven={"agents-box-k1-00000000000000aa"},
    )
    text = progress_to_json(state, now=400.0, wall=10_000.0)
    back = Rollout(image=TARGET, moved={BOX_A: Moved(BOX_A, "rest", 0.0)}, stopped=BOX_B)
    progress_from_json(text, back, now=5.0, wall=10_600.0)  # a new clock, 600s later
    assert (back.checked, back.failures, back.failed) == (12, 3, {BOX_B})
    assert (back.stop_reason, back.resumed, back.proven) == ("failures", "w1", state.proven)
    check = back.checks[BOX_A]
    assert (check.awake_since, check.last_awake, check.ready_since, check.was_ready) == (
        5.0 - 200.0 - 600.0,
        5.0 - 10.0 - 600.0,
        5.0 - 100.0 - 600.0,
        True,
    )
    assert back.moved[BOX_A].woke_at == 5.0 - 200.0 - 600.0
    assert back.baseline_done


def test_a_proof_in_progress_carries_on_across_a_restart() -> None:
    """A woken box is half way through its soak when the operator restarts: the new one finishes the same soak (its
    wake and readiness times come back from the saved progress), rather than starting it again."""
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    config = {"soak_s": 300}
    clock = Clock()
    wall = [50_000.0]
    op = BoxOperator(
        FakeCore(),
        kube,
        cfg(allowed_images=[OLD], rollout=config),
        clock=clock,
        rollout_kube=rollout_kube,
        wall=lambda: wall[0],
    )
    op.run_once()
    _awake_ready(rollout_kube, BOX_A)
    for _ in range(3):  # ready for 120s of its 300
        clock.now += ROLLOUT_RECHECK_S
        wall[0] += ROLLOUT_RECHECK_S
        op.run_once()
    assert BOX_A in op._rollout.checks and BOX_A not in op._rollout.proven
    wall[0] += 30  # away for half a minute
    restarted_clock = Clock()
    restarted = BoxOperator(
        FakeCore(),
        kube,
        cfg(allowed_images=[OLD], rollout=config),
        clock=restarted_clock,
        rollout_kube=rollout_kube,
        wall=lambda: wall[0],
    )
    restarted.run_once()
    check = restarted._rollout.checks[BOX_A]
    assert (
        check.ready_since is not None
        and restarted_clock.now - check.ready_since == pytest.approx(150.0)
    )
    for _ in range(2):
        restarted_clock.now += ROLLOUT_RECHECK_S
        wall[0] += ROLLOUT_RECHECK_S
        restarted.run_once()
    assert BOX_A not in restarted._rollout.proven  # 270s ready
    restarted_clock.now += ROLLOUT_RECHECK_S
    wall[0] += ROLLOUT_RECHECK_S
    restarted.run_once()
    assert BOX_A in restarted._rollout.proven  # 330s: the same soak, finished


def test_a_rollout_block_written_before_the_new_keys_still_loads_with_their_defaults() -> None:
    read = cfg(
        rollout={"paused": False, "canary": [BOX_A], "ready_within_s": 900, "urgency": "high"}
    ).rollout
    assert (read.soak_s, read.stop_after_failures, read.stop_failure_share, read.resume) == (
        300.0,
        3,
        0.02,
        None,
    )


def test_core_s_word_on_which_boxes_ran_before_reaches_the_pass() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"soak_s": 0, "ready_within_s": 120})
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": report["check"],
        "ran_before": [],
        "never_ran": report["check"],
    }
    op.run_once()  # both moved
    for ns in (BOX_A, BOX_B):
        rollout_kube.sts[ns]["spec"]["replicas"] = 1
    for _ in range(4):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert op._rollout.failed == {BOX_A, BOX_B} and op._rollout.uncounted == {BOX_A, BOX_B}
    assert op._rollout.failures == 0 and op._rollout.stopped is None


def test_a_large_fleet_moves_at_the_cap_and_every_round_still_claims() -> None:
    boxes = [f"agents-box-k1-{i:016x}" for i in range(1, 1001)]
    kube = FakeKube()
    kube.boxes = {f"m-{i}": ns for i, ns in enumerate(boxes)}
    rollout_kube = RolloutKube(boxes)
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"urgency": "critical"})
    for round_ in range(1, 4):
        op.run_once()
        assert len(op._core.reports) == round_  # the claim still goes each round
        assert len(rollout_kube.written) == 150 * round_
        clock.now += ROLLOUT_RECHECK_S
    assert cfg(rollout={"max_moves_per_pass": 20}).rollout.max_moves_per_pass == 20
    for bad in (0, 10_001, 1.5, True):
        with pytest.raises(ConfigError):
            cfg(rollout={"max_moves_per_pass": bad})


def test_a_configuration_from_before_with_canaries_still_loads_and_is_warned_about_once(
    caplog,
) -> None:  # type: ignore[no-untyped-def]
    """`rollout.canary` and `rollout.canary_needs_core` from before there were no canaries: taken, whatever they hold,
    and ignored, with one warning per process. Every box moves at its next quiet moment."""
    read = cfg(rollout={"canary": [BOX_A], "canary_needs_core": False}).rollout
    assert read.ignored == ("canary", "canary_needs_core")
    assert cfg(rollout={"canary": "anything"}).rollout.ignored == ("canary",)
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"canary": [BOX_A], "canary_needs_core": True})
    caplog.set_level("WARNING")
    for _ in range(3):
        op.run_once()
        clock.now += ROLLOUT_RECHECK_S
    assert sorted(rollout_kube.written) == [(BOX_A, TARGET), (BOX_B, TARGET)]
    assert caplog.text.count("rollout.canary and rollout.canary_needs_core ignored") == 1
    assert all("canaries" not in r and "wake" not in r for r in op._core.health_asked)


def test_a_box_core_holds_for_a_critical_move_is_moved_at_once() -> None:
    """Core holds a woken box's start because it's behind on a critical update (the operator may not know: its
    history lost, say). The operator moves it as soon as Core says, without waiting for its next pass."""
    from switch_hosted_controller.box_operator import CRITICAL_RECHECK_S

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 1  # awake at the pass
    clock = Clock()
    op = operator(kube, rollout_kube, clock)
    held: list[str] = []
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "move_first": list(held),
        "generation": report.get("generation"),
    }
    op.run_once()
    assert rollout_kube.written == [(BOX_A, TARGET)]  # B is awake
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 0
    held.append(BOX_B)
    clock.now += CRITICAL_RECHECK_S  # well before the next pass
    op.run_once()
    assert (BOX_B, TARGET) in rollout_kube.written
    assert op._rollout.moved[BOX_B].stage == "critical"


def test_while_core_holds_wakes_the_operator_asks_again_within_seconds() -> None:
    from switch_hosted_controller.box_operator import CRITICAL_RECHECK_S

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={})
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "move_first": ["agents-box-k1-00000000000000ee"],
        "generation": report.get("generation"),
    }
    op.run_once()
    asked = len(op._core.health_asked)
    clock.now += CRITICAL_RECHECK_S
    op.run_once()
    assert len(op._core.health_asked) == asked + 1


def test_the_operator_asks_core_every_few_seconds_whatever_it_remembers() -> None:
    """A held wake or a critical target may exist that the operator knows nothing of (its history lost): it asks
    Core every few seconds all the same, so a held box is moved within seconds."""
    from switch_hosted_controller.box_operator import CRITICAL_RECHECK_S

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={})
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "generation": report.get("generation"),
    }
    op.run_once()
    asked = len(op._core.health_asked)
    for _ in range(3):
        clock.now += CRITICAL_RECHECK_S
        op.run_once()
    assert len(op._core.health_asked) == asked + 3


def test_while_boxes_are_behind_on_critical_or_wakes_are_held_claims_skip_the_long_wait() -> None:
    """The claim's 25-second long-poll would hold the 5-second critical passes and held-wake moves back to every 25
    seconds: while either may be pending, the claim answers at once (the loop then pauses 5 seconds)."""
    waits: list[bool] = []

    class Core(FakeCore):
        def claim(self, report=None, wait=True):  # type: ignore[no-untyped-def]
            waits.append(wait)
            return super().claim(report)

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1  # awake behind a critical update
    op = BoxOperator(
        Core(),
        kube,
        cfg(allowed_images=[OLD], rollout={"urgency": "critical"}),
        clock=Clock(),
        rollout_kube=rollout_kube,
    )
    op.run_once()
    assert waits == [False]
    calm = BoxOperator(
        Core(), FakeKube(), cfg(allowed_images=[OLD]), clock=Clock(), rollout_kube=RolloutKube([])
    )
    waits.clear()
    calm.run_once()
    assert waits == [True]


def test_with_unreadable_progress_nothing_moves_even_at_core_s_request() -> None:
    from switch_hosted_controller.box_operator import CRITICAL_RECHECK_S

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    kube.rollout_saved = ("not json", "7")
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    op = operator(kube, rollout_kube, clock)
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "move_first": [BOX_A],
    }
    op._rollout.image = (
        TARGET  # as if a pass on this target had run before the progress turned unreadable
    )
    for _ in range(3):
        op.run_once()
        clock.now += CRITICAL_RECHECK_S
    assert op._rollout_held and rollout_kube.written == []
    assert op._core.__dict__.get("health_asked", []) == []


def test_an_operator_that_lost_its_count_carries_on_from_core_s() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    op = operator(kube, RolloutKube([BOX_A]), Clock(), rollout={})
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "generation": 3,
    }
    op.run_once()
    assert op._rollout.generation == 3


def _run(restart_at: int | None):  # type: ignore[no-untyped-def]
    """Seven boxes, no canary, a stop at the third failed wake: two wakes go well, then one fails after another.
    With `restart_at`, the operator restarts before that step, from `state` trimmed to the moves not yet ready (as a
    trimmed save keeps it) and the progress beside it."""
    import json

    kube = FakeKube()
    kube.boxes = {f"m-{i}": ns for i, ns in enumerate(BOXES)}
    rollout_kube = RolloutKube(BOXES)
    config = {"ready_within_s": 120, "soak_s": 0}
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout=config)
    op.run_once()
    steps = [
        (BOXES[0], True),
        (BOXES[1], True),
        (BOXES[2], False),
        (BOXES[3], False),
        (BOXES[4], False),
    ]
    for i, (ns, ready) in enumerate(steps):
        if i == restart_at:
            saved, version = kube.rollout_saved
            raw = json.loads(saved)
            raw["moved"] = [m for m in raw["moved"] if not m["ready"]]
            kube.rollout_saved = (json.dumps(raw), version)
            clock = Clock()
            clock.now = 5000.0
            op = operator(kube, rollout_kube, clock, rollout=config)
        _wake(rollout_kube, ns, ready)
        for _ in range(4):
            clock.now += ROLLOUT_RECHECK_S
            op.run_once()
        rollout_kube.sts[ns]["spec"]["replicas"] = 0
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    state = op._rollout
    return state.stopped, state.stop_reason, state.failures, state.checked


def test_a_restart_mid_rollout_from_a_trimmed_save_leaves_the_stop_decision_unchanged() -> None:
    expected = _run(None)
    assert expected == (BOXES[4], "failures", 3, 5)
    for restart_at in (1, 2, 3, 4):
        assert _run(restart_at) == expected, restart_at


def test_saved_by_an_operator_from_before_it_carries_on_from_state_alone() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    kube.rollout_saved = (
        f'{{"image":"{TARGET}","moved":[{{"age_s":10,"namespace":"{BOX_A}","ready":false,"stage":"canary"}}],'
        f'"saved_at":0,"stopped":"{BOX_A}"}}',
        "3",
    )
    op = operator(
        kube, rollout_kube, Clock(), rollout={"canary": [BOX_A], "resume": "already-there"}
    )
    op.run_once()
    assert not op._rollout_held
    # No progress beside it: the word already in the configuration has nothing to lift, so the stop holds.
    assert op._rollout.stopped == BOX_A and op._rollout.resumed == "already-there"
    assert rollout_kube.written == []


def test_core_refusing_the_movable_boxes_for_two_hours_pages_once(caplog) -> None:  # type: ignore[no-untyped-def]
    """Without the list, Core goes back to stopping every box behind, with deadlines from publication: fine for a
    moment (a Core from before mid-deploy), worth a page when it lasts."""
    from urllib.error import HTTPError

    class RefusingMovable(FakeCore):
        accept = False

        def claim(self, report=None):  # type: ignore[no-untyped-def]
            self.reports.append(report)
            if report and "rollout_movable" in report and not self.accept:
                raise HTTPError("/claim", 422, "unknown key", {}, None)  # type: ignore[arg-type]
            return None

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    clock = Clock()
    core = RefusingMovable()
    op = BoxOperator(
        core, kube, cfg(allowed_images=[OLD]), clock=clock, rollout_kube=RolloutKube([BOX_A])
    )
    caplog.set_level("ERROR")
    for _ in range(3):
        op.run_once()
        clock.now += 3601
    op.run_once()
    alerts = [r for r in caplog.records if "Core keeps refusing the movable boxes" in r.message]
    assert len(alerts) == 1
    core.accept = True
    clock.now += 3601
    op.run_once()
    assert op._rollout.movable_refused_since is None


def test_the_generation_is_told_to_core_and_survives_a_restart() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"paused": True})
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "generation": report["generation"],
    }
    op.run_once()
    resumed = operator(kube, rollout_kube, clock, rollout={})
    resumed._core.health = op._core.health
    clock.now += ROLLOUT_RECHECK_S
    resumed.run_once()
    assert resumed._rollout.generation == 1
    assert resumed._core.health_asked[-1]["generation"] == 1
    again = operator(kube, rollout_kube, Clock(), rollout={})
    again._core.health = op._core.health
    again.run_once()
    assert again._rollout.generation == 1  # read back, not counted again


def test_restarts_don_t_reset_the_movable_refusal_clock_or_what_was_seen_running_well(
    caplog,
) -> None:  # type: ignore[no-untyped-def]
    from urllib.error import HTTPError

    class RefusingMovable(FakeCore):
        def claim(self, report=None):  # type: ignore[no-untyped-def]
            self.reports.append(report)
            if report and "rollout_movable" in report:
                raise HTTPError("/claim", 422, "unknown key", {}, None)  # type: ignore[arg-type]
            return None

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 1
    rollout_kube.sts[BOX_B]["status"] = {"readyReplicas": 1}  # running well on the old image
    wall = [100_000.0]
    caplog.set_level("ERROR")
    for _ in range(4):  # an operator restarted every hour
        op = BoxOperator(
            RefusingMovable(),
            kube,
            cfg(allowed_images=[OLD], rollout={"canary": [BOX_A]}),
            clock=Clock(),
            rollout_kube=rollout_kube,
            wall=lambda: wall[0],
        )
        op.run_once()
        op._rollout_checked = None
        op.run_once()  # saves what the claim learned
        wall[0] += 3601
    assert BOX_B in op._rollout.seen_well
    assert sum("Core keeps refusing the movable boxes" in r.message for r in caplog.records) == 1


def test_a_long_list_of_failed_boxes_survives_a_restart_whole() -> None:
    """Failed boxes are never counted twice for a target, so the list mustn't be cut on save: a cut box would count
    again after a restart and could stop the rollout again (the resume loop)."""
    from switch_hosted_controller.box_operator import progress_from_json, progress_to_json

    failed = {f"agents-box-k1-{i:016x}" for i in range(1, 2501)}
    state = Rollout(image=TARGET, failed=set(failed), uncounted=set(list(failed)[:1200]))
    back = Rollout(image=TARGET)
    progress_from_json(progress_to_json(state, 0.0, 0.0), back, 0.0, 0.0)
    assert back.failed == failed and back.uncounted == state.uncounted


def test_the_update_history_survives_a_restart() -> None:
    from switch_hosted_controller.box_operator import progress_from_json, progress_to_json

    state = Rollout(image=TARGET, urgency="low", history=[(OLD, "critical")])
    back = Rollout(image=TARGET)
    progress_from_json(progress_to_json(state, 0.0, 0.0), back, 0.0, 0.0)
    assert back.history == [(OLD, "critical")] and back.urgency == "low"


def test_a_critical_backlog_drains_chunk_by_chunk_with_a_claim_between_each() -> None:
    boxes = [f"agents-box-k1-{i:016x}" for i in range(1, 1001)]
    kube = FakeKube()
    kube.boxes = {f"m-{i}": ns for i, ns in enumerate(boxes)}
    rollout_kube = RolloutKube(boxes)
    events: list[str] = []

    class Core(FakeCore):
        def claim(self, report=None, wait=True):  # type: ignore[no-untyped-def]
            events.append(f"claim wait={wait} moved={len(rollout_kube.written)}")
            return super().claim(report)

    op = BoxOperator(
        Core(),
        kube,
        cfg(allowed_images=[OLD], rollout={"urgency": "critical"}),
        clock=Clock(),
        rollout_kube=rollout_kube,
    )
    rounds = 0
    while len(rollout_kube.written) < 1000:
        assert (
            op.run_once() is True or len(rollout_kube.written) == 1000
        )  # busy while the backlog drains
        rounds += 1
    assert rounds == 7  # 150 a chunk
    # A claim after every chunk, without the long wait while there's more to move.
    assert events[0] == "claim wait=False moved=150" and events[5] == "claim wait=False moved=900"


def test_while_boxes_are_behind_on_a_critical_update_passes_come_every_few_seconds() -> None:
    from switch_hosted_controller.box_operator import CRITICAL_RECHECK_S

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1  # awake: Core is to stop it
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"urgency": "critical"})
    op.run_once()
    reads = rollout_kube.reads
    clock.now += CRITICAL_RECHECK_S
    op.run_once()
    assert rollout_kube.reads > reads  # passed again within seconds, not a minute
    # Nothing left behind on critical: back to a pass a minute.
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 0
    clock.now += CRITICAL_RECHECK_S
    op.run_once()  # moves it
    clock.now += CRITICAL_RECHECK_S
    op.run_once()
    reads = rollout_kube.reads
    clock.now += CRITICAL_RECHECK_S
    op.run_once()
    assert rollout_kube.reads == reads
    assert CRITICAL_RECHECK_S <= 10


def test_the_saved_progress_always_fits_a_config_map_at_50000_boxes() -> None:
    """Found by QA: at about 6,100 boxes moved the saved progress passed the 1 MiB a ConfigMap holds. Everything that
    could be saved for 50,000 boxes now fits, and reads back."""
    from switch_hosted_controller.box_image_rollout import Check, Moved
    from switch_hosted_controller.box_operator import (
        MAX_PROGRESS_FAILED,
        ROLLOUT_SAVE_MAX_BYTES,
        progress_from_json,
        rollout_from_json,
        saved_texts,
    )

    boxes = [f"agents-box-k1-{i:016x}" for i in range(50_000)]
    state = Rollout(
        image=TARGET,
        moved={ns: Moved(ns, "rest", float(i), woke_at=float(i)) for i, ns in enumerate(boxes)},
        checks={ns: Check(awake_since=1.0, last_awake=2.0, owner="o" * 43) for ns in boxes[:5_000]},
        failed=set(boxes[:MAX_PROGRESS_FAILED]),
        uncounted=set(boxes[:2_000]),
        counted=set(boxes[2_000:MAX_PROGRESS_FAILED]),
        counted_owners={f"{i:043d}" for i in range(MAX_PROGRESS_FAILED)},
        proven=set(boxes),
        seen_well=set(boxes),
        pressed=set(boxes[:MAX_PROGRESS_FAILED]),
        # The automatic rollback's, at their worst: a critical update stuck on most of the fleet.
        previous={ns: OLD for ns in boxes},
        ready_on_target=set(boxes),
        rolled_back=set(boxes[:30_000]),
        rollback_failed=set(boxes[30_000:35_000]),
        stuck=set(boxes[35_000:40_000]),
        rollback_watch={ns: 5.0 for ns in boxes[:5_000]},
        left_for_a_person=set(boxes[40_000:45_000]),
        capacity=set(boxes[45_000:46_000]),
        said={"rolled_back", "rollback_failed"},
    )
    held = "x" * 50_000
    text, progress = saved_texts(state, 60_000.0, 1_000_000.0, len(held))
    assert progress is not None
    assert len(text) + len(progress) + len(held) <= ROLLOUT_SAVE_MAX_BYTES
    back = rollout_from_json(text, 60_000.0, 1_000_000.0)
    assert back.moved and all(not m.ready for m in back.moved.values())
    # The latest moves are the ones kept.
    assert max(int(ns[-16:], 16) for ns in back.moved) == 49_999
    progress_from_json(progress, back, 60_000.0, 1_000_000.0)
    assert back.failed  # the failed boxes are cut last
    # Never cut: a box lost from these could be sent to the bad target again, or its wakes let go.
    assert back.rolled_back == state.rolled_back and back.rollback_failed == state.rollback_failed
    assert back.stuck == state.stuck and back.capacity == state.capacity and back.said == state.said
    assert back.previous and all(image == OLD for image in back.previous.values())
    # A small rollout keeps everything.
    small = Rollout(image=TARGET, moved={ns: Moved(ns, "rest", 1.0) for ns in boxes[:100]})
    text, _ = saved_texts(small, 10.0, 1_000_000.0)
    assert len(rollout_from_json(text, 10.0, 1_000_000.0).moved) == 100


def test_a_movable_list_longer_than_core_takes_is_cut_with_critical_boxes_first() -> None:
    """Found by QA: past 20,000 movable boxes Core refused the claim's list, and the operator dropped it (and Update
    now with it) for an hour. The claim now names at most what Core takes, the boxes behind on a critical update
    first, and keeps the press word."""
    from switch_hosted_controller.box_operator import CANARIES_KEY, MAX_MOVABLE_SENT, MOVABLE_KEY

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    op = operator(kube, RolloutKube([BOX_A]), Clock())
    op.run_once()
    many = [f"agents-box-k1-{i:016x}" for i in range(MAX_MOVABLE_SENT + 5_000)]
    critical = frozenset(many[-100:])  # sorted last: kept anyway
    op._rollout.movable = frozenset(many)
    op._rollout.critical_movable = critical
    report = op.report()
    sent = report[MOVABLE_KEY]
    assert len(sent) == MAX_MOVABLE_SENT and critical <= set(sent)
    assert sent == sorted(sent) and report[CANARIES_KEY] is True
    op._rollout.movable = frozenset(many[:10])
    assert op.report()[MOVABLE_KEY] == many[:10]


def _rollback_core(op) -> None:  # type: ignore[no-untyped-def]
    """A Core that takes the automatic rollback's fields, and says nothing of health."""
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "generation": report.get("generation"),
        "rollback": True,
    }


def test_a_stuck_box_is_moved_back_and_core_hears_each_step_once() -> None:
    from switch_hosted_controller.box_operator import CRITICAL_RECHECK_S, RECOVERY_KEY

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"ready_within_s": 60, "soak_s": 0})
    _rollback_core(op)
    op.run_once()
    assert sorted(rollout_kube.written) == [(BOX_A, TARGET), (BOX_B, TARGET)]
    # The box image before the move was saved before the move write.
    import json

    assert json.loads(kube.progress_saved)["previous"] == {OLD: [BOX_A, BOX_B]}
    _wake(rollout_kube, BOX_A, False)
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert op._rollout.stuck == {BOX_A}
    assert op._core.health_asked[-1]["stuck"] == [BOX_A]
    assert op.report()[RECOVERY_KEY]["stuck"] == 1
    # Core put it to sleep: moved back at the next pass.
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 0
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert rollout_kube.written[-1] == (BOX_A, OLD)
    told = [r for r in op._core.health_asked if r.get("rolled_back")]
    assert told[-1]["rolled_back"] == [BOX_A] and told[-1]["stuck"] == []
    clock.now += CRITICAL_RECHECK_S
    op.run_once()
    assert not op._core.health_asked[-1].get("rolled_back")  # said once
    assert op.report()[RECOVERY_KEY] == {
        "stuck": 0,
        "rolled_back": 1,
        "rollback_failed": 0,
        "left_for_a_person": 0,
        "waiting_for_room": 0,
    }


def test_a_restart_mid_rollback_carries_on_and_never_moves_a_box_back_twice() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    config = {"ready_within_s": 60, "soak_s": 0}
    op = operator(kube, rollout_kube, clock, rollout=config)
    op.run_once()
    _wake(rollout_kube, BOX_A, False)
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert op._rollout.stuck == {BOX_A}
    # A restart before it's asleep: the new operator knows it's stuck and where it came from.
    restarted = operator(kube, rollout_kube, Clock(), rollout=config)
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 0
    restarted.run_once()
    assert rollout_kube.written[-1] == (BOX_A, OLD)
    # Restarted again: it stays back, never moved to the target or back twice.
    rollout_kube.written.clear()
    again = operator(kube, rollout_kube, Clock(), rollout=config)
    again.run_once()
    assert rollout_kube.written == []
    assert again._rollout.rolled_back == {BOX_A}


def test_an_older_core_never_gets_the_rollback_fields() -> None:
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"ready_within_s": 60, "soak_s": 0})
    op._core.health = lambda report: {"image": report["image"], "healthy": [], "not_healthy": []}
    op.run_once()
    _wake(rollout_kube, BOX_A, False)
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert op._rollout.stuck == {BOX_A}
    assert all("stuck" not in r and "rolled_back" not in r for r in op._core.health_asked)


def test_after_a_restart_the_first_question_already_says_what_was_moved_back() -> None:
    """QA: after a restart the operator didn't yet know Core takes the rollback's
    fields, so its first question said nothing of the boxes moved back, and Core
    held their wakes for a critical move and sent them forward again."""
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    config = {"ready_within_s": 60, "soak_s": 0}
    op = operator(kube, rollout_kube, clock, rollout=config)
    _rollback_core(op)
    op.run_once()
    _wake(rollout_kube, BOX_A, False)
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 0
    clock.now += ROLLOUT_RECHECK_S
    op.run_once()
    assert op._rollout.rolled_back == {BOX_A}
    restarted = operator(kube, rollout_kube, Clock(), rollout=config)
    _rollback_core(restarted)
    restarted.run_once()
    first = restarted._core.health_asked[0]
    assert first.get("rolled_back") == [BOX_A]


def test_an_older_core_refusing_the_fields_is_asked_again_without_them() -> None:
    from urllib.error import HTTPError

    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A}
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    op = operator(kube, rollout_kube, clock, rollout={"ready_within_s": 60, "soak_s": 0})

    def older(report):  # type: ignore[no-untyped-def]
        if {"stuck", "rolled_back"} & set(report):
            raise HTTPError("/rollout/health", 422, "unprocessable", {}, None)  # type: ignore[arg-type]
        return {"image": report["image"], "healthy": [], "not_healthy": []}

    op._core.health = older
    # Just restarted with something to say: the first question carries it, and an older Core refuses it.
    op._rollout = Rollout(image=TARGET, stuck={BOX_A})
    op._ask_core(clock.now, always=True)
    asked = op._core.health_asked
    assert any("stuck" in r for r in asked) and "stuck" not in asked[-1]
    assert op._core_takes_rollback is False


def test_a_restart_doesn_t_page_the_capacity_pause_again(caplog) -> None:  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {"m-a": BOX_A, "m-b": BOX_B}
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_B]["spec"]["replicas"] = 1
    clock = Clock()
    config = {"ready_within_s": 60, "soak_s": 0}
    op = operator(kube, rollout_kube, clock, rollout=config)
    op._core.health = lambda report: {
        "image": report["image"],
        "healthy": [],
        "not_healthy": [],
        "rollback": True,
        "no_room": list(report["check"]),
    }
    op.run_once()
    _wake(rollout_kube, BOX_A, False)
    caplog.set_level("ERROR")
    for _ in range(3):
        clock.now += ROLLOUT_RECHECK_S
        op.run_once()
    assert op._rollout.capacity == {BOX_A}
    assert caplog.text.count("paused for room") == 1
    restarted = operator(kube, rollout_kube, Clock(), rollout=config)
    restarted._core.health = op._core.health
    restarted.run_once()
    assert restarted._rollout.capacity == {BOX_A}
    assert caplog.text.count("paused for room") == 1

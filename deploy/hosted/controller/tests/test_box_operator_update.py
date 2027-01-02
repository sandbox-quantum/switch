"""An asleep box moved at its owner's press (`update` actions): only this machine's live box, only while asleep, only
to the rollout's own target once it has run on it (Core names no image), or back to an image still allowed;
and the claim report that tells Core when a press is offered and what each image is called."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_box_operator import CA, SETTINGS, TOKEN, FakeCore, FakeKube, _http, cfg
from test_box_operator_rollout_wiring import BOX_A, BOX_B, OLD, TARGET, Clock, RolloutKube

from switch_hosted_controller.box_image_rollout import (
    Rollout,
    RolloutSettings,
    rollout_pass,
)
from switch_hosted_controller.box_image_update import BoxChanged
from switch_hosted_controller.box_operator import (
    CANARIES_CONFIGURED_KEY,
    CANARIES_KEY,
    MOVABLE_KEY,
    NAMES_KEY,
    PRESS_HELD_KEY,
    UPDATE,
    UPDATE_FAILURES,
    ActionError,
    BoxOperator,
    ConfigError,
    ProvisionAction,
    config_from,
)
from switch_hosted_controller.box_operator_main import OperatorCoreApi

MACHINE_A = "11111111-2222-4333-8444-555555555555"
MACHINE_B = "22222222-2222-4333-8444-555555555555"
OLD_DIGEST = "sha256:" + "b" * 64
TARGET_DIGEST = "sha256:" + "a" * 64
OTHER = "registry.example/hosted-agents-box@sha256:" + "c" * 64
OTHER_TARGET = "registry.example/hosted-agents-box@sha256:" + "e" * 64


def update_action(**over):  # type: ignore[no-untyped-def]
    raw = {
        "action_id": "u1",
        "machine_id": MACHINE_A,
        "user_keyed_id": None,
        "size": None,
        "claim_token": TOKEN,
        "kind": "update",
        "box_keyed_id": "k1-test-box",
        "namespace": BOX_A,
        "direction": "forward",
        "image_digest": None,
        **over,
    }
    return raw


def operator_with(core: FakeCore, rollout_kube: RolloutKube, clock: Clock, **config):  # type: ignore[no-untyped-def]
    kube = FakeKube()
    kube.boxes = {MACHINE_A: BOX_A, MACHINE_B: BOX_B}
    rollout = dict(config.pop("rollout", {}))
    rollout.setdefault("soak_s", 0)
    config["rollout"] = rollout
    return BoxOperator(
        core,
        kube,
        cfg(allowed_images=[OLD], **config),
        clock=clock,
        sleep=lambda s: None,
        rollout_kube=rollout_kube,
    )


def _open(op: BoxOperator) -> None:
    """One update pass, so the operator has run on this target and takes presses."""
    op.rollout_once()


# ── the action ──────────────────────────────────────────────────────────────


def test_an_update_action_is_read_in_its_fixed_form():
    forward = ProvisionAction.parse(update_action())
    assert (forward.kind, forward.direction, forward.image_digest, forward.namespace) == (
        UPDATE,
        "forward",
        None,
        BOX_A,
    )
    back = ProvisionAction.parse(update_action(direction="back", image_digest=OLD_DIGEST))
    assert (back.direction, back.image_digest) == ("back", OLD_DIGEST)


@pytest.mark.parametrize(
    "bad",
    [
        {"direction": "sideways"},
        {"direction": None},
        {"direction": "forward", "image_digest": OLD_DIGEST},
        {"direction": "back", "image_digest": None},
        {"direction": "back", "image_digest": "registry.example/box@" + OLD_DIGEST},
        {"namespace": "kube-system"},
        {"machine_id": "not-a-machine"},
        {"claim_token": "x"},
        {"target_image": "latest"},
    ],
)
def test_an_update_action_out_of_form_is_refused(bad):  # type: ignore[no-untyped-def]
    with pytest.raises(ActionError):
        ProvisionAction.parse(update_action(**bad))


# ── moving the box ──────────────────────────────────────────────────────────


def test_forward_moves_the_asleep_box_to_the_configured_target_outside_the_rollouts_watch():
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock, rollout={"paused": False})
    _open(op)
    rollout_kube.written.clear()
    rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = OLD
    op._rollout.moved.pop(BOX_A, None)
    op._rollout.moved.pop(BOX_B, None)
    op._rollout_checked = clock.now  # no pass in this round: only the action moves anything
    assert op.run_once() is True
    assert rollout_kube.written == [(BOX_A, TARGET)]
    assert core.calls == [("result", "u1", "done", BOX_A, None)]
    # Not the rollout's move: a press that fails never stops every other box's update.
    assert BOX_A not in op._rollout.moved


def test_a_box_already_on_the_target_is_done_without_a_write():
    rollout_kube = RolloutKube([BOX_A])
    rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    op._rollout_checked = clock.now
    op.run_once()
    assert rollout_kube.written == []
    assert core.calls == [("result", "u1", "done", BOX_A, None)]


def _refused(op: BoxOperator, core: FakeCore) -> str:
    op._rollout_checked = op._clock()
    op.run_once()
    ((_, _, result, _, failed_at),) = core.calls
    assert result == "failed"
    assert failed_at in UPDATE_FAILURES
    return failed_at


def test_an_awake_box_is_never_moved():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1
    rollout_kube.written.clear()
    assert _refused(op, core) == "update_box_awake"
    assert rollout_kube.written == []


def test_a_box_woken_between_the_read_and_the_write_is_not_moved():
    class Waking(RolloutKube):
        def update_image(self, namespace, image, sts=None):  # type: ignore[no-untyped-def]
            raise BoxChanged()

    rollout_kube = Waking([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    op._rollout.image = TARGET
    op._rollout.update_open = True
    assert _refused(op, core) == "update_box_changed"


@pytest.mark.parametrize(
    "over", [{"machine_id": MACHINE_B}, {"namespace": "agents-user-k1-1111111111111111"}]
)
def test_only_the_machine_s_own_live_box_is_moved(over):  # type: ignore[no-untyped-def]
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    clock = Clock()
    core = FakeCore([update_action(**over)])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    rollout_kube.written.clear()
    assert _refused(op, core) == "update_not_mapped"
    assert rollout_kube.written == []


def test_a_retired_box_is_never_moved():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    op._kube.read_list("box-removals")
    op._kube.lists["box-removals"] = {BOX_A: MACHINE_A}
    op._rollout.image = TARGET
    op._rollout.update_open = True
    assert _refused(op, core) == "update_not_mapped"


def test_nothing_moves_forward_while_the_rollout_is_paused():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock, rollout={"paused": True})
    _open(op)
    assert _refused(op, core) == "update_rollout_closed"
    assert rollout_kube.written == []


def test_nothing_moves_forward_once_the_rollout_has_stopped():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    op._rollout.stopped = BOX_B
    assert _refused(op, core) == "update_rollout_closed"


def test_nothing_moves_forward_before_a_pass_on_the_current_target():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    op._rollout = Rollout(image=OLD, update_open=True)  # the last pass was on the target before
    assert _refused(op, core) == "update_rollout_closed"


def test_back_moves_to_an_allowed_previous_image_and_alerts_without_stopping_the_rollout(caplog):  # type: ignore[no-untyped-def]
    rollout_kube = RolloutKube([BOX_A])
    rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    clock = Clock()
    core = FakeCore([update_action(direction="back", image_digest=OLD_DIGEST)])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    op._rollout_checked = clock.now
    op.run_once()
    assert rollout_kube.written == [(BOX_A, OLD)]
    assert core.calls == [("result", "u1", "done", BOX_A, None)]
    assert op._rollout.stopped is None  # one press failing is below the threshold
    assert BOX_A not in op._rollout.moved
    assert op.report()[CANARIES_KEY] is True
    assert (
        "Box operator ALERT: a box didn't start on its new image at its owner's press"
        in caplog.text
    )


@pytest.mark.parametrize("digest", ["sha256:" + "c" * 64, TARGET_DIGEST])
def test_back_never_moves_to_an_image_not_allowed_or_to_the_target(digest):  # type: ignore[no-untyped-def]
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action(direction="back", image_digest=digest)])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    rollout_kube.written.clear()
    assert _refused(op, core) == "update_image_not_allowed"
    assert rollout_kube.written == []


def test_the_result_codes_are_ones_the_core_client_sends():
    api = OperatorCoreApi("https://core.example", Path("/nonexistent"), None)
    sent = []
    api._call = lambda path, body=None, **kw: sent.append((path, body))  # type: ignore[method-assign]
    for code in UPDATE_FAILURES:
        api.result("u1", TOKEN, "failed", BOX_A, code)
    assert len(sent) == len(UPDATE_FAILURES)
    with pytest.raises(ValueError):
        api.result("u1", TOKEN, "failed", BOX_A, "made_up")


# ── the claim report ────────────────────────────────────────────────────────


def test_the_report_offers_update_and_the_release_names():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore()
    op = operator_with(core, rollout_kube, clock, releases={TARGET: "0.3.0", OLD: "0.2.9"})
    op.run_once()
    report = core.reports[-1]
    assert UPDATE in report["capabilities"]
    assert report[CANARIES_KEY] is True
    assert report[CANARIES_CONFIGURED_KEY] is True
    assert report[NAMES_KEY] == {TARGET_DIGEST: "0.3.0", OLD_DIGEST: "0.2.9"}


def test_without_an_update_pass_update_is_not_offered():
    core = FakeCore()
    op = BoxOperator(core, FakeKube(), cfg(), sleep=lambda s: None)
    op.run_once()
    assert UPDATE not in core.reports[-1]["capabilities"]


def test_a_core_from_before_gets_the_claim_without_the_new_keys():
    """Deploying the operator before Core: the press word and names go with the movable list, and are dropped with
    it."""

    class OldCore(FakeCore):
        def claim(self, report=None):  # type: ignore[no-untyped-def]
            self.reports.append(report)
            if report and {MOVABLE_KEY, CANARIES_KEY, CANARIES_CONFIGURED_KEY, NAMES_KEY} & set(
                report
            ):
                raise _http(422)
            return None

    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = OldCore()
    op = operator_with(core, rollout_kube, clock, releases={TARGET: "0.3.0"})
    op.run_once()
    first, kept = core.reports[0], core.reports[1]
    assert {MOVABLE_KEY, CANARIES_KEY, CANARIES_CONFIGURED_KEY, NAMES_KEY} <= set(first)
    assert not {MOVABLE_KEY, CANARIES_KEY, CANARIES_CONFIGURED_KEY, NAMES_KEY} & set(kept)
    assert "rollout" in kept and "boxes" in kept


def test_releases_name_only_images_the_operator_may_run():
    assert cfg().releases == {}
    assert cfg(releases={TARGET: "0.3.0"}).releases == {TARGET: "0.3.0"}
    for bad in (
        {OTHER: "0.3.0"},
        {TARGET: ""},
        {TARGET: "has space"},
        {TARGET: "x" * 33},
        {TARGET: 3},
        [TARGET],
    ):
        with pytest.raises(ConfigError):
            cfg(releases=bad)


def test_a_configuration_from_before_still_reads():
    assert (
        config_from(
            {
                "server_host": "switch-core.example.net",
                "server_cidrs": ["10.0.0.0/28"],
                "server_url": "https://switch-core.example.net",
                "image": TARGET,
                "storage_class": "gp3",
                "proxy_host": "squid.egress-proxy.svc",
                "proxy_port": 3128,
                "zones": ["eu-west-3a"],
                "sizes": {
                    "standard": {
                        "disk": "15Gi",
                        "cpu_request": "250m",
                        "cpu_limit": "4",
                        "memory_request": "1Gi",
                        "memory_limit": "6Gi",
                    }
                },
                "ceiling": 50,
                "default_size": "standard",
            },
            CA,
            SETTINGS,
        ).releases
        == {}
    )


# ── when a press is taken ───────────────────────────────────────────────────


def test_presses_open_with_the_first_pass_on_a_target_and_close_while_held():
    kube = RolloutKube([BOX_A])
    settings = RolloutSettings(image=TARGET, allowed=frozenset({TARGET, OLD}))
    state = rollout_pass(kube, [BOX_A], settings, Rollout(), 0.0)
    assert state.update_open
    assert kube.written == [(BOX_A, TARGET)]  # the automatic rollout moves it too
    paused = RolloutSettings(image=TARGET, allowed=frozenset({TARGET, OLD}), paused=True)
    state = rollout_pass(kube, [BOX_A], paused, state, 60.0)
    assert not state.update_open


def test_update_now_is_offered_and_taken_from_the_first_pass_with_no_canaries():
    """No canary boxes: an owner's press is offered (the claim report says so) and taken as soon as a pass has run
    on the published target. A configuration that still names canaries changes nothing."""
    for rollout in ({}, {"canary": ["agents-user-k1-9999999999999999"]}):
        rollout_kube = RolloutKube([BOX_A])
        clock = Clock()
        core = FakeCore([update_action()])
        op = operator_with(core, rollout_kube, clock, rollout=rollout)
        _open(op)
        rollout_kube.written.clear()
        rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = OLD
        op._rollout_checked = clock.now
        op.run_once()
        assert rollout_kube.written == [(BOX_A, TARGET)], rollout
        assert core.calls == [("result", "u1", "done", BOX_A, None)]
        report = core.reports[-1]
        assert (report[CANARIES_KEY], report[CANARIES_CONFIGURED_KEY]) == (True, True)


def test_update_now_waits_for_a_pass_on_the_published_target():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    assert op.report().get(CANARIES_KEY) is not True
    assert _refused(op, core) == "update_rollout_closed"  # no pass yet on this target
    assert rollout_kube.written == []


def test_forward_finishes_on_the_version_pressed_for_after_the_target_moves_on():
    """The target moved on after Core began restarting the box: it goes to the version its owner pressed for, still
    allowed, and isn't counted as moved by the rollout (which offers the newer one after)."""
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action(target_image="sha256:" + "b" * 12)])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    rollout_kube.written.clear()
    rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    op._rollout.moved.pop(BOX_A, None)
    op._rollout_checked = clock.now
    op.run_once()
    assert rollout_kube.written == [(BOX_A, OLD)]
    assert core.calls == [("result", "u1", "done", BOX_A, None)]
    assert BOX_A not in op._rollout.moved


@pytest.mark.parametrize("closed", ["paused", "stopped"])
def test_forward_to_the_version_pressed_for_is_refused_while_the_rollout_is_closed(closed):  # type: ignore[no-untyped-def]
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action(target_image="sha256:" + "b" * 12)])
    config = {"rollout": {"paused": True}} if closed == "paused" else {}
    op = operator_with(core, rollout_kube, clock, **config)
    _open(op)
    if closed == "stopped":
        op._rollout.stopped = BOX_B
    rollout_kube.written.clear()
    assert _refused(op, core) == "update_rollout_closed"
    assert rollout_kube.written == []


def test_forward_to_a_version_no_longer_allowed_is_refused():
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action(target_image="sha256:" + "d" * 12)])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    rollout_kube.written.clear()
    assert _refused(op, core) == "update_rollout_closed"
    assert rollout_kube.written == []


def test_forward_naming_the_current_target_moves_as_before():
    parsed = ProvisionAction.parse(update_action(target_image="sha256:" + "a" * 12))
    assert parsed.target_image == "sha256:" + "a" * 12
    with pytest.raises(ActionError):
        ProvisionAction.parse(update_action(target_image="sha256:" + "a" * 64))


def test_releases_past_what_core_takes_are_dropped_with_an_alert(monkeypatch, caplog):  # type: ignore[no-untyped-def]
    """Core takes at most 32 release names with a claim; one more and it refuses the whole report. Names past the cap
    are dropped (the target's own name kept) with an ALERT, never the whole configuration refused."""
    from switch_hosted_controller import box_operator

    assert box_operator.MAX_RELEASES == 32
    monkeypatch.setattr(box_operator, "MAX_RELEASES", 1)
    config = cfg(allowed_images=[OLD], releases={TARGET: "0.3.0", OLD: "0.2.9"})
    assert config.releases == {TARGET: "0.3.0"}
    assert "Box operator ALERT: more release names than Core takes" in caplog.text


def test_a_box_the_rollout_moved_then_pressed_never_stops_the_rollout():
    """Found on a local cluster: Core put a pressed box to sleep, the rollout's own pass moved it meanwhile (an asleep
    box behind its target), and when it then failed to come ready the rollout's wake check stopped the fleet. Once
    pressed, a box leaves the rollout's watch, whichever moved it."""
    rollout_kube = RolloutKube([BOX_A])
    clock = Clock()
    core = FakeCore([update_action()])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    assert BOX_A in op._rollout.moved  # the rollout's own pass moved the asleep box
    op._rollout_checked = clock.now
    op.run_once()
    assert core.calls == [("result", "u1", "done", BOX_A, None)]
    assert BOX_A not in op._rollout.moved
    # Woken, and never ready on the new image: not the rollout's to stop on.
    rollout_kube.sts[BOX_A]["spec"]["replicas"] = 1
    clock.now += 10_000
    op._rollout_checked = None
    op.rollout_once()
    assert op._rollout.stopped is None


def test_a_box_moved_back_at_a_press_is_left_alone_by_the_rollout_until_a_new_target():
    """Found on a local cluster: the operator moved a box back after its owner's update didn't start, and the
    automatic rollout moved it straight back onto the broken target, which then stopped the fleet. A box a press moved
    back for target T is known-bad for T: the rollout leaves it on its old image, below the threshold presses stay
    open, and a new target makes it eligible again."""
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    clock = Clock()
    core = FakeCore([update_action(direction="back", image_digest=OLD_DIGEST)])
    op = operator_with(core, rollout_kube, clock)
    _open(op)
    op._rollout_checked = clock.now
    op.run_once()
    assert rollout_kube.written[-1] == (BOX_A, OLD)
    rollout_kube.written.clear()
    for _ in range(3):
        clock.now += 120
        op._rollout_checked = None
        op.rollout_once()
    assert (BOX_A, TARGET) not in rollout_kube.written
    assert op._rollout.stopped is None
    assert op.report()[CANARIES_KEY] is True
    assert op.report()[PRESS_HELD_KEY] == 1
    # Saved with the progress, in a key an older operator never reads: a restarted operator keeps it.
    fresh = operator_with(FakeCore(), rollout_kube, clock)
    fresh._kube.rollout_saved = op._kube.rollout_saved  # type: ignore[attr-defined]
    fresh._kube.press_held_saved = op._kube.press_held_saved  # type: ignore[attr-defined]
    fresh._rollout_checked = None
    fresh.rollout_once()
    assert BOX_A in fresh._rollout.press_held
    # A new target: eligible again.
    op._config = cfg(allowed_images=[OLD, TARGET], image=OTHER_TARGET)
    op._rollout_checked = None
    op.rollout_once()
    assert BOX_A not in op._rollout.press_held


def test_a_failed_press_counts_towards_the_stop_and_closes_update_now(caplog):  # type: ignore[no-untyped-def]
    """P1 criterion 33: a press Core moved back counts towards the rollout's threshold stop, and once the stop trips
    Update now is no longer offered (a press is refused as the rollout closed)."""
    rollout_kube = RolloutKube([BOX_A, BOX_B])
    rollout_kube.sts[BOX_A]["spec"]["template"]["spec"]["containers"][0]["image"] = TARGET
    clock = Clock()
    core = FakeCore([update_action(direction="back", image_digest=OLD_DIGEST)])
    op = operator_with(core, rollout_kube, clock, rollout={"stop_after_failures": 1})
    _open(op)
    assert op._update_open()
    op._rollout_checked = clock.now
    op.run_once()
    assert rollout_kube.written[-1] == (BOX_A, OLD)
    assert op._rollout.stopped == BOX_A and op._rollout.failures == 1
    assert not op._update_open()
    assert "rollout stopped: namespace=" + BOX_A in caplog.text
    # The next press is refused: the rollout is stopped.
    core.actions = [update_action(action_id="u2", machine_id=MACHINE_B, namespace=BOX_B)]
    core.calls.clear()
    assert _refused(op, core) == "update_rollout_closed"

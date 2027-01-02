"""The operator's hard limits, raised for 50,000 boxes (the box ceiling's limit in Core): each limit itself, and that
what's kept under it still fits where it's kept."""

from __future__ import annotations

import copy
import json
import logging
from email.message import Message
from urllib.error import HTTPError

import pytest
from test_box_image_rollout import NEW, OLD, Kube, settings
from test_box_operator import FakeCore, FakeKube, cfg
from test_cluster_watch import node

from switch_hosted_controller import cluster_watch, contract, network_report
from switch_hosted_controller.box_image_rollout import Moved, Rollout, rollout_pass
from switch_hosted_controller.box_operator import (
    MAX_CEILING,
    MAX_SAVED_MOVES,
    ROLLOUT_SAVE_MAX_BYTES,
    BoxOperator,
    ClaimTooLarge,
    ConfigError,
    rollout_from_json,
    rollout_to_json,
    saved_texts,
)
from switch_hosted_controller.cluster_watch import ClusterWatch
from switch_hosted_controller.network_report import (
    POST_MAX_BOXES,
    POST_MAX_BYTES,
    Aggregator,
    Reporter,
)

CORE_MAX_BOXES = 2000  # Core's `hosted_network.MAX_BOXES`, per post


def box_ns(i: int) -> str:
    return f"agents-box-k1-{i:016x}"


# ---- the ceiling ----


def test_the_ceiling_goes_up_to_50000_and_no_further() -> None:
    assert MAX_CEILING == 50_000
    assert cfg(ceiling=50_000).ceiling == 50_000
    with pytest.raises(ConfigError, match="from 1 to 50000"):
        cfg(ceiling=50_001)


# ---- the rollout's saved progress ----


def _waiting(count: int, start: int = 0, passes: int = 15) -> Rollout:
    """`count` boxes moved and not yet ready, over `passes` passes a minute apart, as a critical update leaves them."""
    state = Rollout(image=NEW)
    for i in range(start, start + count):
        state.moved[box_ns(i)] = Moved(box_ns(i), "critical", -60.0 * (i % passes))
    return state


def test_the_saved_progress_names_only_moves_not_yet_ready() -> None:
    state = Rollout(image=NEW)
    a, b = ("agents-box-k1-" + x * 16 for x in "ab")
    state.moved = {a: Moved(a, "rest", 0.0, ready=True), b: Moved(b, "rest", 0.0)}
    back = rollout_from_json(rollout_to_json(state, now=10.0, wall=100.0), now=10.0, wall=100.0)
    assert sorted(back.moved) == [b]


@pytest.mark.parametrize("passes", [15, 50_000])
def test_50000_boxes_waiting_still_fit_the_configmap_cut_to_the_latest(passes: int) -> None:
    """At the ceiling, with every box moved and none ready yet: `state` and the progress beside it are cut
    (`saved_texts`) until they fit, the latest moves kept, and read back as an operator from before reads them."""
    state = _waiting(50_000, passes=passes)
    state.stopped = box_ns(7)
    text, progress = saved_texts(state, now=0.0, wall=1.8e9)
    assert len(text) + len(progress or "") <= ROLLOUT_SAVE_MAX_BYTES
    raw = json.loads(text)
    assert set(raw) == {
        "image",
        "stopped",
        "saved_at",
        "moved",
    }  # exactly what an older operator takes
    back = rollout_from_json(text, now=100.0, wall=1.8e9 + 30)
    assert back.stopped == box_ns(7) and 0 < len(back.moved) <= MAX_SAVED_MOVES


# ---- the network report ----


def _busy_window(boxes: int, hosts: int = 10) -> Aggregator:
    """`boxes` boxes, each reaching `hosts` hosts with two categories: a large, realistic box line."""
    agg = Aggregator()
    for i in range(boxes):
        for h in range(hosts):
            for tag in ("allow:code", "watch:ai"):
                agg.add_line(
                    f"1795680000.123 box-k1-{i:016x} TCP_TUNNEL/200 host{h}.example.com 443 1234567 7654321 {tag}"
                )
    return agg


def test_a_window_of_60000_boxes_is_kept_and_sent_in_posts_core_takes() -> None:
    assert network_report.MAX_BOXES == 60_000
    sent: list[dict] = []
    agg = Aggregator()
    agg.add_line("1795680000.123 - TCP_DENIED/403 blocked.example 443 0 0 -")  # unattributed
    reporter = Reporter(agg, sent.append, clock=iter([0.0, 60.0]).__next__)
    for i in range(60_000):
        agg.add_line(f"1795680000.123 box-k1-{i:016x} TCP_TUNNEL/200 github.com 443 1 1 -")
    assert reporter.tick()
    assert sum(len(body["boxes"]) for body in sent) == 60_000
    assert all(len(body["boxes"]) <= POST_MAX_BOXES == CORE_MAX_BOXES for body in sent)
    assert all(len(json.dumps(body)) <= POST_MAX_BYTES + 4096 for body in sent)
    # The window's own counts go once, with the first post.
    assert [body["unattributed_requests"] for body in sent] == [1] + [0] * (len(sent) - 1)
    assert len({b["box"] for body in sent for b in body["boxes"]}) == 60_000


def test_large_box_lines_split_by_size_too() -> None:
    sent: list[dict] = []
    agg = _busy_window(3_000)
    reporter = Reporter(agg, sent.append, clock=iter([0.0, 60.0]).__next__)
    assert reporter.tick()
    sizes = [len(json.dumps(body, separators=(",", ":"))) for body in sent]
    assert len(sent) > 2 and max(sizes) <= POST_MAX_BYTES + 4096
    assert sum(len(body["boxes"]) for body in sent) == 3_000


def test_a_post_core_misses_carries_only_the_boxes_not_yet_sent() -> None:
    posts: list[dict] = []
    fail = {"at": 2}

    def send(body):  # type: ignore[no-untyped-def]
        if len(posts) == fail["at"]:
            fail["at"] = -1
            raise OSError("down")
        posts.append(body)

    agg = Aggregator()
    for i in range(5_000):
        agg.add_line(f"1795680000.123 box-k1-{i:016x} TCP_TUNNEL/200 github.com 443 1 1 -")
    reporter = Reporter(agg, send, clock=iter([0.0, 60.0, 120.0]).__next__)
    assert not reporter.tick()  # the third post failed
    assert reporter.tick()  # the rest, carried once
    names = [b["box"] for body in posts for b in body["boxes"]]
    assert len(names) == len(set(names)) == 5_000  # each box once, none lost or doubled
    assert all(body["dropped_windows"] == 0 for body in posts)


def test_a_box_past_the_network_limit_counts_as_unattributed(monkeypatch) -> None:
    monkeypatch.setattr(network_report, "MAX_BOXES", 2)
    sent: list[dict] = []
    agg = Aggregator()
    reporter = Reporter(agg, sent.append, clock=iter([0.0, 60.0]).__next__)
    for i in range(3):
        agg.add_line(f"1795680000.123 box-k1-{i:016x} TCP_TUNNEL/200 github.com 443 1 1 -")
    assert reporter.tick()
    assert len(sent[0]["boxes"]) == 2 and sent[0]["unattributed_requests"] == 1


# ---- the cluster report ----


def test_the_cluster_report_names_up_to_5000_nodes() -> None:
    assert cluster_watch.MAX_NODES == 5_000
    nodes = [node(name=f"ip-10-0-{i // 250}-{i % 250}") for i in range(cluster_watch.MAX_NODES + 1)]
    entries = cluster_watch.node_entries(nodes, {}, {}, 0.0)
    assert len(entries) == cluster_watch.MAX_NODES


def test_a_cluster_report_too_large_for_core_is_an_alert(caplog) -> None:  # type: ignore[no-untyped-def]
    class TooLarge:
        def report_cluster(self, report):  # type: ignore[no-untyped-def]
            raise HTTPError("https://core/x", 413, "too large", Message(), None)

    watch = ClusterWatch.__new__(ClusterWatch)
    watch._core = TooLarge()
    watch._last = None
    watch._interval = 60.0
    watch._monotonic = lambda: 0.0
    watch.build = lambda: {"nodes": [{}] * 3, "services": []}  # type: ignore[method-assign]
    assert watch.tick() is False
    assert "Cluster report ALERT: too large" in caplog.text and "nodes=3" in caplog.text


def test_a_cluster_report_core_refuses_is_an_alert(caplog) -> None:  # type: ignore[no-untyped-def]
    """A 422 is refused every round as surely as a 413 (more nodes than an older Core takes, or a field it
    doesn't know), so it pages too, rather than a warning nobody sees while the Machines tab goes stale."""

    class Refusing:
        def report_cluster(self, report):  # type: ignore[no-untyped-def]
            raise HTTPError("https://core/x", 422, "unprocessable", Message(), None)

    watch = ClusterWatch.__new__(ClusterWatch)
    watch._core = Refusing()
    watch._last = None
    watch._interval = 60.0
    watch._monotonic = lambda: 0.0
    watch.build = lambda: {"nodes": [{}] * 7, "services": []}  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        assert watch.tick() is False
    alerts = [
        r for r in caplog.records if "Cluster report ALERT: Core refused it (422)" in r.getMessage()
    ]
    assert (
        len(alerts) == 1
        and alerts[0].levelno == logging.ERROR
        and "nodes=7" in alerts[0].getMessage()
    )
    assert any(
        "Cluster report ALERT: Core refused it" == line["words"] and line["pages"]
        for line in contract.LOG_LINES
    )


# ---- the claim's box lists ----


class TooLargeCore(FakeCore):
    """Core, or a proxy in front of it, refusing a claim body over `limit` bytes."""

    def __init__(self, limit: int, actions=None):  # type: ignore[no-untyped-def]
        super().__init__(actions)
        self.limit = limit

    def claim(self, report=None):  # type: ignore[no-untyped-def]
        self.reports.append(report)
        if len(json.dumps(report or {})) > self.limit:
            raise HTTPError("https://core/x", 413, "too large", Message(), None)
        return self.actions.pop(0) if self.actions else None


def _mid_rollout(core, clock):  # type: ignore[no-untyped-def]
    """An operator with 40 boxes, mid-rollout: its claims carry the box list and the movable list."""
    kube = FakeKube()
    kube.boxes = {f"m-{i}": box_ns(i) for i in range(40)}
    op = BoxOperator(core, kube, cfg(), clock=lambda: clock["now"], sleep=lambda s: None)
    op._rollout_summary = {"image": None, "stage": "rest", "boxes": {}, "blocked": []}
    op._rollout.movable = frozenset(box_ns(i) for i in range(30))
    return op


def test_a_claim_too_large_drops_only_the_box_list_and_keeps_the_movable_list(caplog) -> None:  # type: ignore[no-untyped-def]
    clock = {"now": 0.0}
    full = len(json.dumps(_mid_rollout(FakeCore(), clock).report()))
    core = TooLargeCore(limit=full - 1)
    op = _mid_rollout(core, clock)
    op.run_once()
    first, second = core.reports[:2]
    assert "boxes" in first and "rollout_movable" in first
    assert "boxes" not in second
    assert (
        second["rollout_movable"] == first["rollout_movable"]
        and second["rollout"] == first["rollout"]
    )
    assert "ALERT: the claim with its box lists was too large (413)" in caplog.text
    op.run_once()
    assert "boxes" not in core.reports[-1] and "rollout_movable" in core.reports[-1]  # for the hour
    clock["now"] += 3601
    op.run_once()
    assert "boxes" in core.reports[-2]  # offered again


def test_a_claim_too_large_even_without_its_box_list_claims_nothing(caplog) -> None:  # type: ignore[no-untyped-def]
    """Never a claim without the movable list it had: Core would put every box behind to sleep."""
    core = TooLargeCore(limit=100)
    op = _mid_rollout(core, {"now": 0.0})
    with pytest.raises(ClaimTooLarge):
        op.run_once()
    assert all("rollout_movable" in r for r in core.reports)
    assert "ALERT: the claim was too large even without its box list (413)" in caplog.text
    # Next round: the box list stays out, and still nothing is claimed without the movable list.
    with pytest.raises(ClaimTooLarge):
        op.run_once()
    assert "boxes" not in core.reports[-1] and "rollout_movable" in core.reports[-1]


def test_a_claim_too_large_is_retried_by_the_run_loop() -> None:
    from switch_hosted_controller.box_operator_main import run

    rounds = {"n": 0}

    class Op:
        def run_once(self) -> bool:
            rounds["n"] += 1
            raise ClaimTooLarge()

    run(Op(), stop=lambda: rounds["n"] >= 2, sleep=lambda s: None)  # type: ignore[arg-type]
    assert rounds["n"] == 2


# ---- a restart with the ready boxes dropped decides the same ----


def _restarted(state: Rollout, now: float) -> Rollout:
    """The state as a restarted operator reads it back: ready boxes gone."""
    return rollout_from_json(rollout_to_json(state, now=now, wall=now), now=now, wall=now)


@pytest.mark.parametrize("comes_ready", [True, False])
@pytest.mark.parametrize("urgency", ["low", "critical"])
def test_a_restart_mid_rollout_makes_the_same_stop_and_stage_decisions(
    comes_ready: bool, urgency: str
) -> None:
    """Several boxes moved and come ready, one moved and woken: with and without a restart in between (which drops
    the ready boxes from the saved progress), the pass stops on the same box, or doesn't, at the same stage and with
    the same boxes left to move. No decision in the pass counts the boxes already done."""
    boxes = {box_ns(i): OLD for i in range(1, 12)}
    kube = Kube(boxes)
    s = settings(ready_within_s=60, urgency=urgency)
    state = rollout_pass(kube, boxes, s, Rollout(), now=0.0)
    for _ in range(3):  # the moved boxes wake and come ready
        for ns in kube.updated:
            kube.wake(ns)
        state = rollout_pass(kube, boxes, s, state, now=10.0)
    # Every box has moved; most have come ready. Put the late ones back to sleep, then wake one that never comes
    # ready (or does).
    kube.sts[box_ns(11)]["spec"]["replicas"] = 0
    kube.sts[box_ns(11)]["status"] = {}
    state.moved[box_ns(11)].ready = False
    state.moved[box_ns(11)].came_ready = False
    state.moved[box_ns(11)].at = 20.0
    state = rollout_pass(kube, boxes, s, state, now=21.0)
    assert sum(m.ready for m in state.moved.values()) >= 9
    restarted = _restarted(state, now=22.0)
    assert len(restarted.moved) < len(state.moved)  # ready boxes gone from the saved progress

    kube.wake(box_ns(11), ready=comes_ready)

    kube_b = copy.deepcopy(kube)
    kept = rollout_pass(kube, boxes, s, state, now=30.0)
    back = rollout_pass(kube_b, boxes, s, restarted, now=30.0)
    kept = rollout_pass(kube, boxes, s, kept, now=200.0)
    back = rollout_pass(kube_b, boxes, s, back, now=200.0)
    # One stuck box doesn't stop the update under #2775's failure share: with no image to go back to, it's left
    # for a person, the same with or without the restart.
    assert kept.stopped == back.stopped
    assert (
        kept.left_for_a_person == back.left_for_a_person == (set() if comes_ready else {box_ns(11)})
    )
    assert (kept.stage, kept.blocked, kept.movable) == (back.stage, back.blocked, back.movable)
    assert kube.updated == kube_b.updated

"""Core's hard limits for hosted boxes, raised for 50,000 boxes (`hosted_box_ceiling`'s limit): each limit itself,
past 20,000 and at the edge."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from switch_core.gateway import hosted_controller
from switch_core.gateway.hosted_controller import (
    MAX_CLUSTER_REPORT_BYTES,
    USAGE_LOG_MAX_BOXES,
    usage_due,
)
from switch_core.gateway.hosted_network import MAX_BOXES, NetworkReport
from switch_core.gateway.hosted_provisioner import (
    MAX_REPORTED_BOXES,
    ClaimRequest,
    ListedReport,
)
from switch_core.visibility.cluster_report import MAX_NODES, ClusterReport
from tests.switch_core.test_config_gateway_admission import _config

MACHINE = "11111111-2222-3333-4444-555555555555"


def _ns(i: int) -> str:
    return f"agents-box-k1-{i:016x}"


def test_the_box_ceiling_goes_up_to_50000_and_no_further(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOSTED_BOX_CEILING", "50000")
    assert _config().hosted_box_ceiling == 50_000
    monkeypatch.setenv("HOSTED_BOX_CEILING", "50001")
    with pytest.raises(ValidationError):
        _config()


@pytest.mark.parametrize("field", ["boxes", "rollout_movable"])
def test_a_claim_lists_up_to_60000_boxes(field: str) -> None:
    assert MAX_REPORTED_BOXES == 60_000
    names = [_ns(i) for i in range(MAX_REPORTED_BOXES)]
    assert len(getattr(ClaimRequest.model_validate({field: names}), field)) == 60_000
    with pytest.raises(ValidationError):
        ClaimRequest.model_validate({field: [*names, _ns(10**9)]})


def test_the_removals_report_lists_up_to_60000_boxes() -> None:
    entry = {"namespace": _ns(1), "machine_id": MACHINE}
    report = ListedReport.model_validate({"entries": [entry] * MAX_REPORTED_BOXES})
    assert len(report.entries) == 60_000
    with pytest.raises(ValidationError):
        ListedReport.model_validate({"entries": [entry] * (MAX_REPORTED_BOXES + 1)})


def _box(i: int) -> dict:
    return {
        "box": f"box-k1-{i:016x}",
        "requests": 1,
        "denied": 0,
        "bytes_up": 1,
        "bytes_down": 1,
        "distinct_hosts": 0,
        "hosts": [],
    }


def test_a_network_report_carries_up_to_60000_boxes() -> None:
    assert MAX_BOXES == 60_000
    boxes = [_box(i) for i in range(MAX_BOXES)]
    body = {"window_seconds": 60, "unattributed_requests": 0, "boxes": boxes}
    assert len(NetworkReport.model_validate(body).boxes) == 60_000
    with pytest.raises(ValidationError):
        NetworkReport.model_validate({**body, "boxes": [*boxes, _box(10**9)]})


def _node(i: int) -> dict:
    # As long as a node can be: the longest name, every figure, a uid.
    return {
        "name": f"{i:08d}" + "n" * 245,
        "zone": "z" * 40,
        "memory_used_pct": 99.999999999,
        "memory_booked_pct": 99.999999999,
        "gate": "passed",
        "held_minutes": 100_000,
        "uid": "0" * 8 + "-0000-0000-0000-" + "0" * 12,
    }


def test_a_cluster_report_names_up_to_10000_nodes_within_its_byte_cap() -> None:
    assert MAX_NODES == 10_000
    nodes = [_node(i) for i in range(MAX_NODES)]
    body = {"nodes": nodes, "services": []}
    assert len(ClusterReport.model_validate(body).nodes) == 10_000
    assert len(json.dumps(body).encode()) < MAX_CLUSTER_REPORT_BYTES
    with pytest.raises(ValidationError):
        ClusterReport.model_validate({**body, "nodes": [*nodes, _node(10**7)]})


def test_usage_is_logged_once_a_minute_for_every_box_up_to_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 20,000 boxes and more, each box's usage is still logged once a
    minute, not on every report (the times aren't cleared below the limit)."""
    assert USAGE_LOG_MAX_BOXES == 60_000
    monkeypatch.setattr(hosted_controller, "_usage_logged_at", {})
    ids = [f"m{i}" for i in range(50_000)]
    assert all(usage_due(m, 0.0) for m in ids)
    assert not any(usage_due(m, 30.0) for m in ids)
    assert all(usage_due(m, 61.0) for m in ids)

"""Core's hard limits for hosted boxes, raised for 50,000 boxes (`hosted_box_ceiling`'s limit): each limit itself,
past 20,000 and at the edge."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from pydantic import ValidationError

from switch_core.body_limit import BodyLimit
from switch_core.config import SwitchConfig
from switch_core.gateway import hosted_controller
from switch_core.gateway.hosted_controller import (
    MAX_CLUSTER_REPORT_BYTES,
    USAGE_LOG_MAX_BOXES,
    usage_due,
)
from switch_core.gateway.hosted_network import MAX_BOXES, NetworkReport
from switch_core.gateway.hosted_provisioner import (
    MAX_LISTED_REMOVALS,
    MAX_REPORTED_BOXES,
    ClaimRequest,
    ListedReport,
)
from switch_core.security_events import LOGGER_NAME
from switch_core.visibility.cluster_report import MAX_NODES, ClusterReport
from tests.switch_core.gateway.test_cloud_controller_machines import (
    HEADERS,
    _hosted_app,
)
from tests.switch_core.gateway.test_hosted_box_removal import (  # noqa: F401
    REMOVER,
    _claim,
    _delete,
    _fresh_refusal_budget,
    app,
)
from tests.switch_core.gateway.test_hosted_network import (  # noqa: F401
    NETWORK,
    _logged,
    network_app,
)
from tests.switch_core.gateway.test_hosted_provisioner import (  # noqa: F401
    PROVISIONER,
    _bearer,
    provisioner_app,
)
from tests.switch_core.management.harness import Harness, add_member, build_harness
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
def test_a_claim_lists_up_to_55000_boxes(field: str) -> None:
    assert MAX_REPORTED_BOXES == 55_000
    names = [_ns(i) for i in range(MAX_REPORTED_BOXES)]
    assert len(getattr(ClaimRequest.model_validate({field: names}), field)) == 55_000
    with pytest.raises(ValidationError):
        ClaimRequest.model_validate({field: [*names, _ns(10**9)]})


def test_the_removals_report_lists_up_to_20000_boxes() -> None:
    entry = {"namespace": _ns(1), "machine_id": MACHINE}
    report = ListedReport.model_validate({"entries": [entry] * MAX_LISTED_REMOVALS})
    assert len(report.entries) == 20_000
    with pytest.raises(ValidationError):
        ListedReport.model_validate({"entries": [entry] * (MAX_LISTED_REMOVALS + 1)})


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


def test_a_network_report_post_carries_up_to_2000_boxes() -> None:
    assert MAX_BOXES == 2000
    boxes = [_box(i) for i in range(MAX_BOXES)]
    body = {"window_seconds": 60, "unattributed_requests": 0, "boxes": boxes}
    assert len(NetworkReport.model_validate(body).boxes) == 2000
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


def test_a_cluster_report_names_up_to_5000_nodes_within_its_byte_cap() -> None:
    assert MAX_NODES == 5_000
    nodes = [_node(i) for i in range(MAX_NODES)]
    body = {"nodes": nodes, "services": []}
    assert len(ClusterReport.model_validate(body).nodes) == 5_000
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


# ── Full-size requests through the app, with the body cap every request meets ──
#
# In production these routes sit behind `BodyLimit` at `request_max_bytes`
# (4 MiB by default); each test puts it in front of the route the same way and
# posts the largest body the operator ever sends.


@pytest.fixture
def harness(session_factory) -> Harness:  # type: ignore[no-untyped-def]
    return build_harness(session_factory)


REQUEST_MAX_BYTES = SwitchConfig.model_fields["request_max_bytes"].default


def _behind_the_body_cap(client: httpx.AsyncClient) -> httpx.AsyncClient:
    inner = client._transport.app  # type: ignore[attr-defined]
    client._transport = httpx.ASGITransport(  # type: ignore[attr-defined]
        app=BodyLimit(
            inner,
            request_max_bytes=REQUEST_MAX_BYTES,
            upload_max_bytes=REQUEST_MAX_BYTES,
        )
    )
    return client


async def _post(client: httpx.AsyncClient, path: str, body: object, headers: dict):  # type: ignore[no-untyped-def]
    content = json.dumps(body, separators=(",", ":")).encode()
    response = await client.post(
        path, content=content, headers={**headers, "content-type": "application/json"}
    )
    return response, len(content)


def _person_ns(i: int) -> str:
    # The longer of the two kinds of name a box has (31 characters).
    return f"agents-user-k1-{i:016x}"


async def test_a_claim_with_both_box_lists_full_is_taken(provisioner_app) -> None:  # noqa: F811
    names = [_person_ns(i) for i in range(MAX_REPORTED_BOXES)]
    client = _behind_the_body_cap(provisioner_app.client)
    response, size = await _post(
        client,
        "/hosted-provisioner/claim",
        {
            "boxes_live": 50_000,
            "ceiling": 50_000,
            "boxes": names,
            "rollout_movable": names,
        },
        _bearer(PROVISIONER),
    )
    assert response.status_code in (200, 204), response.text[:200]
    assert size < REQUEST_MAX_BYTES  # about 3.8 MB
    too_many, _ = await _post(
        client,
        "/hosted-provisioner/claim",
        {"boxes": [*names, _person_ns(10**9)]},
        _bearer(PROVISIONER),
    )
    assert too_many.status_code == 422


async def test_the_removals_report_at_full_size_is_taken(app) -> None:  # noqa: F811
    await _delete(app)
    claimed = await _claim(app)
    entry = {"namespace": claimed["namespace"], "machine_id": app.machine_id}
    client = _behind_the_body_cap(app.client)
    response, size = await _post(
        client,
        "/hosted-provisioner/removals/listed",
        {"entries": [entry] * MAX_LISTED_REMOVALS},
        _bearer(REMOVER),
    )
    assert response.status_code == 200, response.text[:200]
    assert size < REQUEST_MAX_BYTES  # about 1.9 MB


def _busy_box(i: int) -> dict:
    """A box line as large as the reporter makes them: ten hosts, each with categories."""
    categories = {
        f"cat-{c}": {"requests": 123_456, "policy": "allow"} for c in range(4)
    }
    return {
        "box": f"box-k1-{i:016x}",
        "requests": 1_234_567,
        "denied": 1_234,
        "bytes_up": 123_456_789_012,
        "bytes_down": 123_456_789_012,
        "categories": categories,
        "distinct_hosts": 4_999,
        "hosts": [
            {
                "host": f"{h:08x}",
                "requests": 123_456,
                "denied": 12,
                "bytes_up": 12_345_678_901,
                "bytes_down": 12_345_678_901,
                "categories": categories,
            }
            for h in range(10)
        ],
    }


# The reporter's own bound on a post (`network_report.POST_MAX_BYTES`).
REPORTER_POST_MAX_BYTES = 512 * 1024


@pytest.mark.parametrize("busy", [True, False])
async def test_a_full_network_report_post_is_taken(network_app, busy: bool) -> None:  # noqa: F811
    """The largest post the reporter sends: `MAX_BOXES` quiet boxes, or as many
    of the largest box lines as fit its 512 KiB bound."""
    if busy:
        boxes: list[dict] = []
        while len(json.dumps(boxes)) < REPORTER_POST_MAX_BYTES:
            boxes.append(_busy_box(len(boxes)))
    else:
        boxes = [_box(i) for i in range(MAX_BOXES)]
    client = _behind_the_body_cap(network_app.client)
    response, size = await _post(
        client,
        "/hosted-network/report",
        {"window_seconds": 60, "boxes": boxes, "unattributed_requests": 0},
        _bearer(NETWORK),
    )
    assert response.status_code == 204, response.text[:200]
    assert size < REQUEST_MAX_BYTES


async def test_a_full_cluster_report_is_taken(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness.session_factory, owner) as hosted:
        client = _behind_the_body_cap(hosted)
        response, size = await _post(
            client,
            "/hosted-controller/cluster",
            {"nodes": [_node(i) for i in range(MAX_NODES)], "services": []},
            HEADERS,
        )
    assert response.status_code == 200, response.text[:200]
    assert size < MAX_CLUSTER_REPORT_BYTES < REQUEST_MAX_BYTES  # about 2.3 MB


async def test_one_window_in_several_posts_is_counted_whole_and_once(
    network_app,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Core keeps nothing per window: each post's boxes are their own lines
    (the monitors sum the lines), so a window split across posts loses or
    replaces nothing. The reporter puts the window's unattributed and dropped
    counts on its first post only, so they're counted once. Nothing limits how
    many posts a reporter makes: the gateway only bounds requests at once, and
    the reporter sends one at a time."""
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    first = [_box(i) for i in range(MAX_BOXES)]
    second = [_box(MAX_BOXES + i) for i in range(5)]
    for boxes, unattributed in ((first, 4), (second, 0)):
        sent = await network_app.client.post(
            "/hosted-network/report",
            headers=_bearer(NETWORK),
            json={
                "window_seconds": 60,
                "boxes": boxes,
                "unattributed_requests": unattributed,
            },
        )
        assert sent.status_code == 204, sent.text[:200]
    lines = _logged(caplog, "hosted.box_network")
    assert len(lines) == MAX_BOXES + 5
    assert {details["box"] for _, details in lines} == {
        b["box"] for b in first + second
    }
    [(_, gap)] = _logged(caplog, "hosted.box_network_unattributed")
    assert gap["requests"] == 4

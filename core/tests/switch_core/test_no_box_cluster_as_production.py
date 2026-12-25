"""Without a box cluster, Core behaves exactly as production does today.

Production has no box cluster (no `provisioner_token`), and serves desktop
agents, self-installed controllers and frozen v1 machines. Each test here pins
one behaviour that boxes changed back to what it was before boxes, on a server
without a box cluster, next to its box-cluster side where that's quick to show.
The Postgres halves sit with their features: the managed-agent view
(`management/test_gateway_routes.py`), the hosted controller's listing, owner
summary and refusals (`gateway/test_hosted_controller.py`), the cloud-machine
lists (`gateway/test_hosted_open_to_all.py`) and `management_tenant_ids`
(`management/test_workspace_allowed.py`). The host-gave-up reply is no longer
one of them: it is told in every deployment
(`delivery/test_host_gave_up_reply.py`)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, TypeAdapter, ValidationError

from switch_core import box_cluster
from switch_core.db.models import UsageMetric
from switch_core.gateway import tenants
from switch_core.gateway.schemas import BudgetCreateRequest, BudgetUpdateRequest
from switch_core.management.schemas import StatusReport
from switch_core.tenant_context import tenant_scope
from tests.switch_core.management.harness import fixture


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch):
    def _set(on: bool) -> None:
        monkeypatch.setattr(box_cluster, "_process_on", on)

    return _set


# ── A3: a refused controller credential ─────────────────────────────────


class _Calls:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, *args: object, **kwargs: object) -> None:
        self.calls.append(kwargs)


def _middleware() -> Any:
    from switch_core.bridges.agent.auth import BearerAuthMiddleware

    middleware: Any = object.__new__(BearerAuthMiddleware)
    middleware._refusals = SimpleNamespace(
        refused=_Calls(), locked=lambda _address: True, retry_after_s=lambda _a: 60
    )
    return middleware


_SCOPE = {
    "type": "http",
    "method": "GET",
    "client": ("203.0.113.9", 4000),
    "headers": [],
    "path": "/v1/management/controllers/me",
}


@pytest.mark.parametrize("on", [False, True])
async def test_a_refused_controller_credential_is_logged_and_locked_out_only_with_a_box_cluster(
    cluster, on: bool
) -> None:
    """Without a box cluster, a stale laptop or headless controller gets its
    plain 401, as before: no WARN, and its address is never locked out."""
    cluster(on)
    middleware = _middleware()
    middleware._record_refusal("invalid_credential", _SCOPE["path"], _SCOPE)
    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    answered = await middleware._locked_out(
        SimpleNamespace(signature_valid=lambda _t: False),
        "a-stale-token",
        _SCOPE["path"],
        _SCOPE,
        AsyncMock(),
        send,
    )
    assert answered is on
    assert len(middleware._refusals.refused.calls) == (2 if on else 0)
    assert bool(sent) is on


# ── A4: a bridge's second copy of a post ───────────────────────────────


@pytest.mark.parametrize("on", [False, True])
async def test_the_duplicate_post_check_runs_only_with_a_box_cluster(
    cluster, on: bool
) -> None:
    """Without a box cluster the inbound path is as before: no once-only read,
    so the post goes on to its room."""
    from switch_core.bridges.collaboration.collaboration_core import (
        CollaborationCore,
    )
    from switch_core.bridges.collaboration.models import InboundMessage

    cluster(on)
    checked: list[str] = []
    went_on: list[str] = []

    async def _already_handed_in(msg: InboundMessage) -> bool:
        checked.append(msg.channel_id)
        return True

    async def _create_room_for_channel(**_kwargs: object) -> None:
        went_on.append("room")

    async def _no(*_args: object, **_kwargs: object) -> bool:
        return False

    bridge = SimpleNamespace(
        _is_registered_agent=_no,
        _already_handed_in=_already_handed_in,
        _create_room_for_channel=_create_room_for_channel,
        _handle_text_answer=_no,
        _channel_to_room={},
        _channel_locks={},
    )
    msg = InboundMessage(
        channel_id="C1",
        channel_name="general",
        channel_type="channel_public",
        sender_id="U1",
        sender_name="ada",
        content="hello",
        message_ref="m-1",
    )
    await CollaborationCore._handle_inbound_message(bridge, msg)  # type: ignore[arg-type]
    assert checked == (["C1"] if on else [])
    assert went_on == ([] if on else ["room"])


# ── A5 and A6: a controller's status report ────────────────────────────


@pytest.mark.parametrize("on", [False, True])
async def test_a_status_report_reads_and_locks_only_with_a_box_cluster(
    cluster, monkeypatch, on: bool
) -> None:
    """Without a box cluster: no read of the bound agents, no lock on the
    previous report, and a session state kept as sent, as before boxes."""
    from switch_core.bridges.agent.auth import ControllerPrincipal
    from switch_core.management import service as service_module
    from switch_core.management.service import ManagementService

    cluster(on)
    monkeypatch.setattr(service_module, "controller_release_view", lambda *_: None)
    controller = SimpleNamespace(
        id="c",
        status={},
        status_seq=None,
        last_seen_at=None,
        connected_at=None,
        disconnected_at=None,
        kind="local",
        features=[],
        assignment_revision=3,
        owner_id="u",
    )
    listed = AsyncMock(return_value=[])
    locked = AsyncMock(return_value=(None, None))
    stored_status = AsyncMock(return_value=True)
    svc: Any = object.__new__(ManagementService)
    svc.definitions = SimpleNamespace(list_for_controller=listed)
    svc.controllers = SimpleNamespace(
        lock_previous_report=locked, record_status=stored_status
    )
    svc._principal_controller = AsyncMock(return_value=controller)
    svc.now = lambda: datetime.now(UTC)
    svc.user_changes = SimpleNamespace(publish=lambda *_: None)
    svc.telemetry = None
    svc.settings = SimpleNamespace(
        status_interval_seconds=30,
        wait_limit_seconds=600,
        controller_release=None,
        feature_flags={},
    )
    report = fixture("status_request.json")
    report["agents"][0]["session"] = "active"
    await svc.record_status(
        AsyncMock(),
        ControllerPrincipal(
            controller_id="c", owner_id="u", tenant_id="t", key_id=None
        ),
        StatusReport.model_validate(report),
    )
    calls = 1 if on else 0
    assert listed.await_count == calls
    assert locked.await_count == calls
    assert stored_status.await_args is not None
    stored = stored_status.await_args.kwargs["status"]
    # The agent isn't bound to this controller: a box cluster drops its state.
    assert ("session" in stored["agents"][0]) is not on


def _report_0_39() -> dict:
    """A report as a 0.39-era self-installed controller sent it: no device id,
    no start time or updater, provider problem notes beside the fields."""
    report = fixture("status_request.json")
    report["controller"] = {
        "version": "0.39.0",
        "protocol": 2,
        "assignment_revision": 3,
    }
    del report["machine"]["device_id"]
    report["providers"][0]["version_problem"] = "Older than this controller supports."
    report["providers"][1]["auth_problem"] = "Not installed."
    return report


@pytest.mark.parametrize("era", ["current", "0.39"])
@pytest.mark.parametrize("on", [False, True])
def test_a_desktop_and_a_0_39_era_report_are_accepted(
    cluster, on: bool, era: str
) -> None:
    """A current desktop controller's report and one from the 0.39 era read
    either way."""
    cluster(on)
    body = fixture("status_request.json") if era == "current" else _report_0_39()
    report = StatusReport.model_validate(body)
    dumped = report.model_dump(mode="json", exclude_unset=True)
    assert dumped["controller"] == body["controller"]
    assert [a["agent_id"] for a in dumped["agents"]] == [
        a["agent_id"] for a in body["agents"]
    ]


# Values boxes' strict types refuse, or retired fields boxes drop, which a
# report kept as sent before boxes.
_LOOSE_MACHINE = {
    "mem_anon_bytes": "lots",
    "disk_scope": "system",
    "valve_parks": -1,
    "gateway_capped": "yes",
    "memory_note": "a free-text note",
}
_LOOSE_AGENT = {"session": "sleepy", "busy": 1, "ai_calls_today": -3}


def _loose_report() -> dict:
    report = fixture("status_request.json")
    report["machine"].update(_LOOSE_MACHINE)
    report["agents"][0].update(_LOOSE_AGENT)
    return report


def test_without_a_box_cluster_a_report_is_read_as_before_boxes(cluster) -> None:
    """Nothing boxes declared refuses a report, and nothing is dropped: each
    value is kept as sent, as `extra="allow"` kept it."""
    cluster(False)
    dumped = StatusReport.model_validate(_loose_report()).model_dump(
        mode="json", exclude_unset=True
    )
    for key, value in _LOOSE_MACHINE.items():
        assert dumped["machine"][key] == value
    for key, value in _LOOSE_AGENT.items():
        assert dumped["agents"][0][key] == value


def test_with_a_box_cluster_the_same_report_is_refused(cluster) -> None:
    cluster(True)
    with pytest.raises(ValidationError):
        StatusReport.model_validate(_loose_report())


def test_every_field_boxes_declared_is_loosened_without_a_box_cluster() -> None:
    """A guard: a field boxes add to a status report must be loosened too, or a
    desktop or self-installed controller could be refused for it."""
    from switch_core.management.schemas import (
        AgentStatus,
        MachineStatus,
        _BeforeBoxesAgentStatus,
        _BeforeBoxesMachineStatus,
    )

    machine_before_boxes = {
        "platform",
        "disk_free_bytes",
        "disk_total_bytes",
        "mem_free_bytes",
        "mem_total_bytes",
        "sessions_running",
        "sessions_max",
        "workspaces_dir",
        "device_id",
    }
    agent_before_boxes = {
        "agent_id",
        "applied_revision",
        "process",
        "attached",
        "sessions",
        "restarts_10m",
        "oom_kills",
        "directory",
        "since",
        "reason",
        "detail",
    }
    for model, loose, before in (
        (MachineStatus, _BeforeBoxesMachineStatus, machine_before_boxes),
        (AgentStatus, _BeforeBoxesAgentStatus, agent_before_boxes),
    ):
        for name in set(model.model_fields) - before:
            assert loose.model_fields[name].annotation is Any, name


# ── A7: budgets in every workspace ─────────────────────────────────────


def _errors(model: type[BaseModel], body: dict) -> list[dict] | None:
    try:
        TypeAdapter(model).validate_python(body)
    except ValidationError as error:
        return [
            {**e, "ctx": {k: str(v) for k, v in e["ctx"].items()}} if "ctx" in e else e
            for e in error.errors(include_url=False)
        ]
    return None


@pytest.mark.parametrize(
    "metric", [UsageMetric.AWAKE_MINUTES.value, UsageMetric.HOSTED_AI_CALLS.value]
)
def test_without_a_box_cluster_a_hosted_budget_is_refused_as_an_unknown_metric(
    cluster, metric: str
) -> None:
    """As before boxes: a field error naming the metrics there are, before the
    handler runs."""
    cluster(False)
    body = {
        "agent_id": None,
        "metric": metric,
        "model": "",
        "amount_limit": 300,
        "period_hours": 24,
    }
    errors = _errors(BudgetCreateRequest, body)
    assert errors is not None
    assert errors[0]["loc"] == ("metric",) and errors[0]["type"] == "enum"
    cluster(True)
    turns = {**body, "metric": UsageMetric.TURNS.value}
    assert _errors(BudgetCreateRequest, turns) is None


def test_with_a_box_cluster_an_awake_minutes_budget_is_accepted(cluster) -> None:
    cluster(True)
    body = {
        "agent_id": None,
        "metric": UsageMetric.AWAKE_MINUTES.value,
        "model": "",
        "amount_limit": 300,
        "period_hours": 24,
    }
    assert _errors(BudgetCreateRequest, body) is None


@pytest.mark.parametrize("on", [False, True])
async def test_a_budget_change_is_audited_only_with_a_box_cluster(
    cluster, monkeypatch, on: bool
) -> None:
    cluster(on)
    record = AsyncMock()
    monkeypatch.setattr(tenants, "record_audit_event", record)
    await tenants._audit_budget(
        AsyncMock(),
        tenant_id="t",
        actor_id="u",
        action="budget.created",  # type: ignore[arg-type]
        budget_id="b",
        details={},
    )
    assert record.await_count == (1 if on else 0)


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("change", ["update", "delete"])
async def test_the_budget_is_read_before_a_change_only_with_a_box_cluster(
    cluster, monkeypatch, on: bool, change: str
) -> None:
    """Without a box cluster, no extra read before an update or delete."""
    cluster(on)
    monkeypatch.setattr(tenants, "record_audit_event", AsyncMock())
    row = AsyncMock(return_value=None)
    monkeypatch.setattr(tenants, "_budget_row", row)
    monkeypatch.setattr(tenants, "_budget_standing", AsyncMock())
    store = AsyncMock()
    store.update.return_value = SimpleNamespace(
        metric="turns", model="", agent_id=None, amount_limit=5, period_hours=24
    )
    common: dict[str, Any] = {
        "tenant_id": "t",
        "budget_id": "b",
        "session": AsyncMock(),
        "budget_store": store,
        "user": SimpleNamespace(id="u"),
    }
    with tenant_scope("t"):
        if change == "update":
            await tenants.update_budget(
                body=BudgetUpdateRequest(amount_limit=5, period_hours=24), **common
            )
        else:
            await tenants.delete_budget(**common)
    assert row.await_count == (1 if on else 0)


# ── B: hosted agents' own flags ─────────────────────────────────────────


def _flag_keys(app: FastAPI, path: str) -> list[str]:
    return [flag["key"] for flag in TestClient(app).get(path).json()["flags"]]


@pytest.mark.parametrize("on", [False, True])
def test_the_flag_lists_leave_hosted_flags_out_without_a_box_cluster(
    cluster, on: bool
) -> None:
    """The agent API's and the gateway's lists, as before boxes without one."""
    from switch_core.bridges.agent.api.handlers import router as agent_router
    from switch_core.bridges.agent.auth import get_agent_from_scope
    from switch_core.bridges.agent.dependencies import get_config as agent_config
    from switch_core.feature_flags import ECOSYSTEM_SHOW_OWNERS, HOSTED_AWAKE_BUDGETS
    from switch_core.gateway.auth import get_authenticated_user_id
    from switch_core.gateway.dependencies import get_config as gateway_config
    from switch_core.gateway.feature_flags import router as flags_router

    cluster(on)
    flags = {ECOSYSTEM_SHOW_OWNERS: True, HOSTED_AWAKE_BUDGETS: True}
    config = SimpleNamespace(feature_flags=flags)
    expected = list(flags) if on else [ECOSYSTEM_SHOW_OWNERS]

    agent_app = FastAPI()
    agent_app.include_router(agent_router, prefix="/agent")
    agent_app.dependency_overrides[get_agent_from_scope] = lambda: SimpleNamespace(
        id="a"
    )
    agent_app.dependency_overrides[agent_config] = lambda: config
    assert _flag_keys(agent_app, "/agent/feature-flags") == expected

    gateway_app = FastAPI()
    gateway_app.include_router(flags_router)
    gateway_app.dependency_overrides[get_authenticated_user_id] = lambda: "u"
    gateway_app.dependency_overrides[gateway_config] = lambda: config
    assert _flag_keys(gateway_app, "/feature-flags") == expected

"""The owner's cloud machine: its summary, ensuring it, and stopping, starting
and retrying it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from switch_core.box_cluster import box_cluster_on
from switch_core.db.models import TENANT_ZERO_ID, AgentController, CloudMachine
from switch_core.db.stores.hosted_machine_store import (
    MACHINE_STOPPED_BY_ADMIN,
    MACHINES_FULL,
)
from switch_core.db.tenant_lookup import tenants_of_cloud_machine
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.hosted_machines import WORKSPACE_CONNECT_TIMEOUT
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.test_hosted_controller import (  # noqa: F401
    ControllerApp,
    controller_app,
    enrolled,
    join_workspace,
    machine_of,
    observe,
    report_status,
    update_machine,
    workspace_of,
)
from tests.switch_core.hosted_machine_helpers import add_tenant

FIXTURES = Path(__file__).parent.parent / "fixtures" / "hosted_machines"
HEARTBEAT = {
    "disk": {"total_bytes": 214748364800, "available_bytes": 204010946560},
    "memory": {"total_bytes": 17179869184, "available_bytes": 12884901888},
    "controllers": {},
}


async def _lifecycle(app: ControllerApp, action: str, revision: int):
    return await app.client.post(
        f"/hosted-machines/{app.machine_id}/lifecycle",
        json={"action": action, "revision": revision},
    )


async def test_summary_has_the_contract_shape(controller_app):  # noqa: F811
    app = controller_app
    controller_id, agent_ids = await enrolled(app, agents=1)
    expected = json.loads((FIXTURES / "machine_summary_sleeping.json").read_text())
    # The fixture is the v2-off shape, which Switch Console's own test parses
    # too. With a box cluster, the summary also names the backend and carries the
    # cloud figures; with it off, it is exactly the fixture and none of them.
    # `start` is null here: a v1 machine, and asleep.
    v2_only = ("room", "awake", "start")
    assert not set(v2_only) & set(expected)
    if box_cluster_on():
        expected["backend"] = "vm"
        expected.update(dict.fromkeys(v2_only))
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        revision=expected["revision"],
        instance_type="c7i.2xlarge",
        heartbeat=HEARTBEAT,
        heartbeat_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    listed = await app.client.get("/hosted-machines")
    assert listed.status_code == 200, listed.text
    (summary,) = listed.json()["machines"]
    assert set(summary) == set(expected)
    if not box_cluster_on():
        assert not set(v2_only) & set(summary)
    assert set(summary["disk"]) == set(expected["disk"])
    assert set(summary["memory"]) == set(expected["memory"])
    varying = ("machine_id", "heartbeat_at", "agents", "controller_id")
    assert {key: value for key, value in summary.items() if key not in varying} == {
        key: value for key, value in expected.items() if key not in varying
    }
    assert summary["machine_id"] == app.machine_id
    assert summary["agents"] == agent_ids
    assert summary["controller_id"] == controller_id
    assert datetime.fromisoformat(summary["heartbeat_at"]) == datetime(
        2026, 1, 1, tzinfo=UTC
    )
    single = await app.client.get(f"/hosted-machines/{app.machine_id}")
    assert single.json() == summary


async def test_a_machine_that_never_enrolled_reports_no_usage_or_agents(
    controller_app,  # noqa: F811
):
    app = controller_app
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert (
        summary["disk"],
        summary["memory"],
        summary["heartbeat_at"],
        summary["agents"],
        summary["controller_id"],
        summary["sleeping"],
    ) == (None, None, None, [], None, False)
    # Nothing for Your cloud without a controller report. Without a box
    # cluster, the summary is as before boxes, without those keys.
    if box_cluster_on():
        assert (summary["room"], summary["awake"]) == (None, None)
    else:
        assert not {"room", "awake"} & set(summary)


async def test_the_summary_lists_the_agents_placed_on_its_controller(
    controller_app,  # noqa: F811
):
    app = controller_app
    controller_id, agent_ids = await enrolled(app, agents=2)
    await report_status(
        app,
        controller_id,
        disk_free_bytes=10,
        disk_total_bytes=100,
        mem_free_bytes=5,
        mem_total_bytes=50,
        sessions_running=0,
    )
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert summary["agents"] == sorted(agent_ids)
    assert summary["controller_id"] == controller_id
    assert summary["disk"] == {"total_bytes": 100, "available_bytes": 10}
    assert summary["memory"] == {"total_bytes": 50, "available_bytes": 5}
    assert summary["heartbeat_at"] is not None


async def test_the_disk_says_it_is_the_workspace_only_when_the_box_says_so(
    controller_app,  # noqa: F811
):
    """The apps show a disk only when it is the agents' own volume: a box on
    the old image reports its controller's small volume, unmarked."""
    app = controller_app
    controller_id, _ = await enrolled(app, agents=1)
    figures = dict(
        disk_free_bytes=12, disk_total_bytes=15, mem_free_bytes=5, mem_total_bytes=50
    )

    await report_status(app, controller_id, sessions_running=0, **figures)
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert summary["disk"] == {"total_bytes": 15, "available_bytes": 12}

    await report_status(
        app, controller_id, sessions_running=0, disk_scope="workspace", **figures
    )
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    # The box-cluster switch: without a box cluster, the summary is exactly as before boxes.
    if box_cluster_on():
        assert summary["disk"] == {
            "total_bytes": 15,
            "available_bytes": 12,
            "scope": "workspace",
        }
    else:
        assert summary["disk"] == {"total_bytes": 15, "available_bytes": 12}
    # Memory is never marked.
    assert summary["memory"] == {"total_bytes": 50, "available_bytes": 5}

    # Unknown (0 of 0) is no disk at all, marked or not.
    await report_status(
        app,
        controller_id,
        sessions_running=0,
        disk_scope="workspace",
        **{**figures, "disk_free_bytes": 0, "disk_total_bytes": 0},
    )
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert summary["disk"] is None

    # "unknown" is passed on as it is, so the apps know not to show it.
    await report_status(
        app, controller_id, sessions_running=0, disk_scope="unknown", **figures
    )
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    if box_cluster_on():
        assert summary["disk"] == {
            "total_bytes": 15,
            "available_bytes": 12,
            "scope": "unknown",
        }
    else:
        assert summary["disk"] == {"total_bytes": 15, "available_bytes": 12}

    # A mark from outside the fixed set is stored and served as "unknown".
    await report_status(
        app, controller_id, sessions_running=0, disk_scope="system", **figures
    )
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    stored = (await machine_of(app.factory, app.machine_id)).heartbeat
    assert stored is not None
    if box_cluster_on():
        unknown = {"total_bytes": 15, "available_bytes": 12, "scope": "unknown"}
        assert summary["disk"] == unknown
        assert stored["disk"] == unknown
    else:
        assert summary["disk"] == {"total_bytes": 15, "available_bytes": 12}
        assert stored["disk"] == {"total_bytes": 15, "available_bytes": 12}


async def test_your_cloud_figures_come_from_this_workspace_s_controller(
    controller_app,  # noqa: F811
):
    """Room to work and sessions awake, from the last report of the controller
    the machine enrolled as here. What an older box still says of its daily
    call cap is not shown."""
    app = controller_app
    controller_id, _ = await enrolled(app, agents=1)
    async with app.factory() as session:
        controller = await session.get(AgentController, controller_id)
        assert controller is not None
        controller.status = {
            "machine": {
                "mem_total_bytes": 8 * 1024**3,
                "mem_free_bytes": 2 * 1024**3,
                "sessions_running": 3,
                "sessions_max": 15,
                "gateway_calls_today": 40,
                "gateway_capped": False,
                "gateway_daily_cap": 200,
            },
            "agents": [],
        }
        await session.commit()
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert summary["room"] == {"used_bytes": 6 * 1024**3, "total_bytes": 8 * 1024**3}
    assert summary["awake"] == {"running": 3, "max": 15}
    assert "ai_calls_today" not in summary


async def test_other_owners_machines_read_as_missing(controller_app):  # noqa: F811
    app = controller_app
    fastapi_app = app.client._transport.app
    fastapi_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="someone-else"
    )
    assert (await app.client.get("/hosted-machines")).json() == {
        "available": True,
        "machines": [],
        "box_elsewhere": False,
    }
    assert (
        await app.client.get(f"/hosted-machines/{app.machine_id}")
    ).status_code == 404
    assert (await _lifecycle(app, "stop", 1)).status_code == 404
    assert (await machine_of(app.factory, app.machine_id)).desired_state == "running"


async def test_stop_then_start(controller_app):  # noqa: F811
    app = controller_app
    stopped = await _lifecycle(app, "stop", 1)
    assert stopped.status_code == 200, stopped.text
    machine = stopped.json()["machine"]
    assert (
        machine["desired_state"],
        machine["stop_reason"],
        machine["sleeping"],
        machine["revision"],
    ) == ("stopped", "owner", False, 2)

    assert (await _lifecycle(app, "start", 1)).status_code == 409
    started = await _lifecycle(app, "start", 2)
    assert started.status_code == 200, started.text
    machine = started.json()["machine"]
    assert (machine["desired_state"], machine["stop_reason"], machine["revision"]) == (
        "running",
        None,
        3,
    )


async def test_revision_leniency_only_while_idle_sleeping(controller_app):  # noqa: F811
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        desired_state="stopped",
        stop_reason="idle",
        state="stopped",
        revision=5,
    )
    stale = await _lifecycle(app, "start", 3)
    assert stale.status_code == 409
    assert stale.json() == {"detail": "revision mismatch"}
    started = await _lifecycle(app, "start", 4)
    assert started.status_code == 200, started.text
    assert started.json()["machine"]["revision"] == 6
    assert (await _lifecycle(app, "stop", 5)).json() == {"detail": "revision mismatch"}


async def test_retry_only_from_error(controller_app):  # noqa: F811
    app = controller_app
    assert (await _lifecycle(app, "retry", 1)).status_code == 409
    await update_machine(
        app.factory,
        app.machine_id,
        state="error",
        error="The instance could not start.",
        error_code="instance_failed",
    )
    retried = await _lifecycle(app, "retry", 1)
    assert retried.status_code == 200, retried.text
    machine = retried.json()["machine"]
    assert (machine["state"], machine["error"], machine["error_code"]) == (
        "queued",
        None,
        None,
    )
    assert machine["revision"] == 2


async def test_retry_requeues_the_retire_of_a_machine_in_error(controller_app):  # noqa: F811
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="error",
        desired_state="retained",
        error="The instance could not stop.",
        error_code="instance_failed",
    )
    for action in ("stop", "start"):
        assert (await _lifecycle(app, action, 1)).status_code == 409
    retried = await _lifecycle(app, "retry", 1)
    assert retried.status_code == 200, retried.text
    machine = retried.json()["machine"]
    assert (
        machine["state"],
        machine["desired_state"],
        machine["error"],
        machine["revision"],
    ) == ("queued", "retained", None, 2)


@pytest.mark.parametrize(
    "values",
    [
        {"desired_state": "retained"},
        {"state": "retained", "desired_state": "retained"},
        {"state": "deleting", "desired_state": "deleted"},
        {"state": "error", "desired_state": "deleted"},
    ],
)
@pytest.mark.parametrize("action", ["stop", "start", "retry"])
async def test_a_retired_machine_refuses_lifecycle(controller_app, values, action):  # noqa: F811
    app = controller_app
    await update_machine(app.factory, app.machine_id, **values)
    refused = await _lifecycle(app, action, 1)
    assert refused.status_code == 409


async def test_stop_then_start_before_the_stop_lands_waits_for_a_fresh_status_report(
    controller_app,  # noqa: F811
):
    app = controller_app
    controller_id, _ = await enrolled(app, agents=1)
    await observe(app.client, app.machine_id, state="running", revision=1)
    await report_status(app, controller_id, sessions_running=0)
    assert (await machine_of(app.factory, app.machine_id)).state == "ready"

    stopped = await _lifecycle(app, "stop", 1)
    assert stopped.status_code == 200, stopped.text
    started = await _lifecycle(app, "start", 2)
    assert started.status_code == 200, started.text
    assert (
        started.json()["machine"]["state"],
        started.json()["machine"]["revision"],
    ) == ("provisioning", 3)

    await report_status(app, controller_id, sessions_running=0)
    assert (await machine_of(app.factory, app.machine_id)).state == "provisioning"
    await observe(app.client, app.machine_id, state="running", revision=3)
    observed = await machine_of(app.factory, app.machine_id)
    assert (observed.state, observed.running_observed_at is not None) == (
        "provisioning",
        True,
    )
    await report_status(app, controller_id, sessions_running=0)
    assert (await machine_of(app.factory, app.machine_id)).state == "ready"


async def _ensure(app: ControllerApp):
    return await app.client.post("/hosted-machines/ensure")


async def test_ensure_returns_the_owner_s_machine_and_claims_one_when_missing(
    controller_app,  # noqa: F811
):
    app = controller_app
    reused = await _ensure(app)
    assert reused.status_code == 200, reused.text
    assert (reused.json()["machine_id"], reused.json()["state"]) == (
        app.machine_id,
        "queued",
    )
    await update_machine(
        app.factory, app.machine_id, state="deleted", desired_state="deleted"
    )
    claimed = await _ensure(app)
    assert claimed.status_code == 200, claimed.text
    body = claimed.json()
    # A person keeps one machine id for life: it comes back, as a box.
    assert (body["machine_id"], body["backend"]) == (app.machine_id, "box")
    assert (body["state"], body["desired_state"], body["agents"]) == (
        "queued",
        "running",
        [],
    )
    async with app.factory() as session:
        machine = await session.get(CloudMachine, body["machine_id"])
        assert machine is not None
    assert (await workspace_of(app.factory, body["machine_id"])).owner_id == (
        app.owner_id
    )


async def test_ensure_wakes_a_sleeping_machine_but_not_one_its_owner_stopped(
    controller_app,  # noqa: F811
):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        revision=2,
    )
    woken = (await _ensure(app)).json()
    assert (woken["desired_state"], woken["stop_reason"], woken["revision"]) == (
        "running",
        None,
        3,
    )
    await update_machine(
        app.factory, app.machine_id, desired_state="stopped", stop_reason="owner"
    )
    left = (await _ensure(app)).json()
    assert (left["desired_state"], left["stop_reason"], left["revision"]) == (
        "stopped",
        "owner",
        3,
    )


@pytest.mark.parametrize(
    "values",
    [
        {"state": "stopped"},
        {"state": "error", "error_code": "machine_needs_attention"},
    ],
)
@pytest.mark.parametrize("action", ["stop", "start", "retry"])
async def test_the_owner_cannot_undo_an_administrator_s_stop(
    controller_app,  # noqa: F811
    values,
    action,
):
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        desired_state="stopped",
        stop_reason="admin",
        **values,
    )
    refused = await _lifecycle(app, action, 1)
    assert refused.status_code == 409
    assert refused.json() == {"detail": MACHINE_STOPPED_BY_ADMIN}
    ensured = await _ensure(app)
    assert ensured.status_code == 200, ensured.text
    assert (
        ensured.json()["desired_state"],
        ensured.json()["stop_reason"],
        ensured.json()["stopped_by_admin"],
        ensured.json()["revision"],
    ) == ("stopped", "owner", True, 1)


async def test_an_owner_with_a_stale_view_is_told_of_the_administrator_s_stop(
    controller_app,  # noqa: F811
):
    """The administrator's stop moved the revision past the owner's view."""
    app = controller_app
    await update_machine(
        app.factory,
        app.machine_id,
        state="stopped",
        desired_state="stopped",
        stop_reason="admin",
        revision=2,
    )
    refused = await _lifecycle(app, "start", 1)
    assert refused.status_code == 409
    assert refused.json() == {"detail": MACHINE_STOPPED_BY_ADMIN}


async def test_ensure_returns_a_machine_in_error_as_it_is(controller_app):  # noqa: F811
    app = controller_app
    await update_machine(
        app.factory, app.machine_id, state="error", error="The instance failed."
    )
    response = await _ensure(app)
    assert response.status_code == 200, response.text
    assert (response.json()["state"], response.json()["revision"]) == ("error", 1)


async def test_ensure_refuses_when_every_machine_is_in_use(controller_app):  # noqa: F811
    app = controller_app
    # Capacity counts boxes: the fixture's machine takes the only one.
    await update_machine(app.factory, app.machine_id, backend="box")
    app.config.hosted_launch_capacity = 1
    fastapi_app = app.client._transport.app
    fastapi_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="someone-else"
    )
    refused = await _ensure(app)
    assert refused.status_code == 409
    assert refused.json() == {"detail": MACHINES_FULL}


@pytest.mark.parametrize(
    "disabled", ["flag", "capacity", "settings", "tenant", "no-tenant"]
)
async def test_ensure_is_unavailable_when_machines_are_not_enabled(
    controller_app,  # noqa: F811
    disabled,
):
    app = controller_app
    fastapi_app = app.client._transport.app
    if disabled == "flag":
        app.config.hosted_agents_enabled = False
    elif disabled == "capacity":
        app.config.hosted_launch_capacity = 0
    elif disabled == "settings":
        fastapi_app.state.hosted_controller_settings = None
    elif disabled == "tenant":
        fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
            update={"allowed_tenant_ids": ["another-tenant"]}
        )
    else:
        fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
            update={"allowed_tenant_ids": []}
        )
    response = await _ensure(app)
    assert response.status_code == 503
    assert response.json() == {"detail": "This server does not support cloud agents."}
    assert (await app.client.get("/hosted-machines")).json()["available"] is False


@pytest.mark.parametrize("listed", [None, ["*"], "*"])
async def test_every_workspace_may_use_machines_when_none_is_listed(
    controller_app,  # noqa: F811
    listed,
):
    """For a box, `"*"` (as a list or bare) admits every workspace and unset
    admits none; an admitted second workspace then meets the one-workspace
    rule. (A v1 owner keeps v1's reading: `test_box_cluster`.)"""
    app = controller_app
    await update_machine(app.factory, app.machine_id, backend="box")
    fastapi_app = app.client._transport.app
    fastapi_app.state.hosted_controller_settings = (
        HostedControllerSettings.model_validate(
            {**app.settings.model_dump(), "allowed_tenant_ids": listed}
            # A box cluster's config names its box operator.
            | {
                "token": app.settings.token.get_secret_value(),
                "provisioner_token": "p" * 32,
            },
        )
    )
    async with app.factory() as session:
        await add_tenant(session, "tenant-b")
        await session.commit()
    with tenant_scope("tenant-b"):
        joined = await _ensure(app)
    if listed is None:
        assert joined.status_code == 503
        assert joined.json() == {"detail": "This server does not support cloud agents."}
        return
    # The list admits the workspace; a box then serves one workspace for now,
    # so the claim from a second one is refused by that rule, not the list.
    assert joined.status_code == 409, joined.text
    assert joined.json()["code"] == "box_one_workspace"
    assert await tenants_of_cloud_machine(app.factory, app.machine_id) == [
        TENANT_ZERO_ID
    ]


async def test_a_workspace_off_the_list_is_refused_and_not_joined(
    controller_app,  # noqa: F811
):
    app = controller_app
    async with app.factory() as session:
        await add_tenant(session, "tenant-b")
        await session.commit()
    with tenant_scope("tenant-b"):
        refused = await _ensure(app)
    assert refused.status_code == 503
    assert refused.json() == {"detail": "This server does not support cloud agents."}
    assert await tenants_of_cloud_machine(app.factory, app.machine_id) == [
        TENANT_ZERO_ID
    ]
    assert (await _ensure(app)).status_code == 200


def _allow_users(app: ControllerApp, user_ids: list[str] | None) -> None:
    fastapi_app = app.client._transport.app
    fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
        update={"allowed_user_ids": user_ids}
    )


async def _machine_count(app: ControllerApp) -> int:
    async with app.factory() as session:
        return len((await session.execute(select(CloudMachine.id))).all())


async def test_a_listed_account_in_a_listed_workspace_can_claim(
    controller_app,  # noqa: F811
):
    app = controller_app
    _allow_users(app, [app.owner_id, "someone-else"])
    await update_machine(
        app.factory, app.machine_id, state="deleted", desired_state="deleted"
    )
    claimed = await _ensure(app)
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["backend"] == "box"  # a box, never a v1 machine
    assert (await app.client.get("/hosted-machines")).json()["available"] is True


@pytest.mark.parametrize("listed", [["someone-else"], []])
async def test_an_account_off_the_list_in_a_listed_workspace_is_refused_alike(
    controller_app,  # noqa: F811
    listed,
):
    app = controller_app
    _allow_users(app, listed)
    # It already has a machine: still refused, and nothing about it changes.
    refused = await _ensure(app)
    assert refused.status_code == 503
    # Word for word the answer a workspace off its list gets: no hint which list.
    assert refused.json() == {"detail": "This server does not support cloud agents."}
    assert (await app.client.get("/hosted-machines")).json()["available"] is False
    assert (await machine_of(app.factory, app.machine_id)).revision == 1
    # With no live machine, it can't claim one either.
    await update_machine(
        app.factory, app.machine_id, state="deleted", desired_state="deleted"
    )
    before = await _machine_count(app)
    assert (await _ensure(app)).status_code == 503
    assert await _machine_count(app) == before


@pytest.mark.parametrize(("backend", "admitted"), [("vm", True), ("box", False)])
async def test_no_account_list_admits_a_v1_owner_but_nobody_to_a_box(
    controller_app,  # noqa: F811
    backend: str,
    admitted: bool,
):
    """Left out, as configs did before boxes: a v1 owner keeps their machine;
    nobody gets a box until the server names them or sets `"*"`."""
    app = controller_app
    await update_machine(app.factory, app.machine_id, backend=backend)
    _allow_users(app, None)
    ensured = await _ensure(app)
    available = (await app.client.get("/hosted-machines")).json()["available"]
    assert ensured.status_code == (200 if admitted else 503)
    assert available is admitted


async def test_every_account_is_said_with_a_star_only_with_v2_on(
    controller_app,  # noqa: F811
):
    app = controller_app
    _allow_users(app, ["*"])
    expected = box_cluster_on()  # without a box cluster, "*" names nobody real
    assert ((await _ensure(app)).status_code == 200) is expected
    assert (await app.client.get("/hosted-machines")).json()["available"] is expected


async def test_the_account_list_never_widens_the_workspace_list(
    controller_app,  # noqa: F811
):
    app = controller_app
    fastapi_app = app.client._transport.app
    fastapi_app.state.hosted_controller_settings = app.settings.model_copy(
        update={
            "allowed_tenant_ids": ["another-tenant"],
            "allowed_user_ids": [app.owner_id],
        }
    )
    assert (await _ensure(app)).status_code == 503
    assert (await app.client.get("/hosted-machines")).json()["available"] is False


def test_the_account_list_is_optional_in_the_config_file():
    base = {
        "allowed_tenant_ids": ["t1"],
        "token": "x" * 32,
        "agent_api_endpoint": "https://switch.example.com/api/agent",
    }
    assert (
        HostedControllerSettings.model_validate_json(json.dumps(base)).allowed_user_ids
        is None
    )
    listed = HostedControllerSettings.model_validate_json(
        json.dumps({**base, "allowed_user_ids": ["u1"]})
    )
    assert listed.allowed_user_ids == ["u1"]
    with pytest.raises(ValueError):
        HostedControllerSettings.model_validate_json(
            json.dumps({**base, "allowed_user_ids": [""]})
        )


async def test_ensure_from_another_workspace_joins_the_owner_s_machine(
    controller_app,  # noqa: F811
):
    app = controller_app
    app.settings.allowed_tenant_ids = ["*"] if box_cluster_on() else None
    await update_machine(
        app.factory,
        app.machine_id,
        state="ready",
        running_observed_at=datetime.now(UTC),
    )
    async with app.factory() as session:
        await add_tenant(session, "tenant-b")
        await session.commit()
    with tenant_scope("tenant-b"):
        joined = await _ensure(app)
        assert joined.status_code == 200, joined.text
        body = joined.json()
        assert (body["machine_id"], body["state"], body["revision"]) == (
            app.machine_id,
            "provisioning",
            2,
        )
        assert (body["agents"], body["controller_id"]) == ([], None)
        workspace = await workspace_of(app.factory, app.machine_id)
    assert workspace.id != app.workspace_id
    # Seen from the first workspace too, the machine is starting again.
    here = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert (here["state"], here["revision"]) == ("provisioning", 2)


async def test_another_workspace_sees_the_machine_ready_once_its_controller_reports(
    controller_app,  # noqa: F811
):
    app = controller_app
    here, _ = await enrolled(app, agents=1)
    there = await join_workspace(app, "tenant-b", agents=2, member=True)
    await observe(app.client, app.machine_id, state="running", revision=1)
    await report_status(app, here, sessions_running=0)
    assert (await machine_of(app.factory, app.machine_id)).state == "ready"
    mine = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert mine["state"] == "ready"
    with tenant_scope(there.tenant_id):
        theirs = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
        assert (
            theirs["state"],
            theirs["error"],
            theirs["controller_id"],
            sorted(theirs["agents"]),
        ) == ("provisioning", None, there.controller_id, sorted(there.agent_ids))
        assert (await app.client.get("/hosted-machines")).json()["machines"] == [theirs]
        await report_status(app, there.controller_id, sessions_running=0)
        theirs = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
        assert (theirs["state"], theirs["error"]) == ("ready", None)
    assert mine["agents"] != theirs["agents"]


async def test_a_workspace_whose_controller_never_connects_reads_as_in_error(
    controller_app,  # noqa: F811
):
    app = controller_app
    here, _ = await enrolled(app, agents=0)
    there = await join_workspace(app, "tenant-b", agents=0, member=True)
    await update_machine(
        app.factory,
        app.machine_id,
        state="provisioning",
        running_observed_at=datetime.now(UTC) - timedelta(minutes=11),
    )
    await report_status(app, here, sessions_running=0)
    assert (await machine_of(app.factory, app.machine_id)).state == "ready"
    with tenant_scope(there.tenant_id):
        theirs = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert (theirs["state"], theirs["error"]) == ("error", WORKSPACE_CONNECT_TIMEOUT)
    mine = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert (mine["state"], mine["error"]) == ("ready", None)


async def test_a_workspace_the_machine_does_not_serve_lists_no_machine(
    controller_app,  # noqa: F811
):
    app = controller_app
    async with app.factory() as session:
        await add_tenant(session, "tenant-b")
        await session.commit()
    with tenant_scope("tenant-b"):
        assert (await app.client.get("/hosted-machines")).json() == {
            "available": False,
            "machines": [],
            "box_elsewhere": False,
        }
        assert (
            await app.client.get(f"/hosted-machines/{app.machine_id}")
        ).status_code == 404
        assert (await _lifecycle(app, "stop", 1)).status_code == 404
    assert (await machine_of(app.factory, app.machine_id)).desired_state == "running"


async def test_stopping_a_ready_machine_reads_as_ready_until_it_stops(
    controller_app,  # noqa: F811
):
    app = controller_app
    controller_id, _ = await enrolled(app, agents=0)
    await observe(app.client, app.machine_id, state="running", revision=1)
    await report_status(app, controller_id, sessions_running=0)
    stopped = await _lifecycle(app, "stop", 1)
    assert stopped.status_code == 200, stopped.text
    machine = stopped.json()["machine"]
    assert (machine["state"], machine["desired_state"], machine["revision"]) == (
        "ready",
        "stopped",
        2,
    )
    await observe(app.client, app.machine_id, state="stopping", revision=2)
    summary = (await app.client.get(f"/hosted-machines/{app.machine_id}")).json()
    assert summary["state"] == "stopping"


async def test_each_workspace_sees_only_its_own_box(controller_app):  # noqa: F811
    """A person has a box in each workspace they use: each workspace lists,
    reads and acts on its own, and another workspace's box of theirs is not
    found there, as someone else's machine is."""
    from tests.switch_core.hosted_machine_helpers import seed_machine

    app = controller_app
    await update_machine(
        app.factory, app.machine_id, backend="box", tenant_id=TENANT_ZERO_ID
    )
    async with app.factory() as session:
        await add_tenant(session, "tenant-b")
        await session.commit()
    with tenant_scope("tenant-b"):
        async with app.factory() as session:
            other = await seed_machine(
                session,
                owner_id=app.owner_id,
                state="ready",
                desired_state="running",
                stop_reason=None,
                revision=1,
                backend="box",
            )
            await session.commit()
            other_id = other.id
    # Even with a row here, as an older box shared into a second workspace
    # had, another workspace's box is not this workspace's.
    async with app.factory() as session:
        from tests.switch_core.hosted_machine_helpers import add_workspace

        await add_workspace(session, other, created_at=datetime.now(UTC))
        await session.commit()

    listed = (await app.client.get("/hosted-machines")).json()
    assert [m["machine_id"] for m in listed["machines"]] == [app.machine_id]
    # It knows there's a box elsewhere, never which workspace it's in.
    assert listed["box_elsewhere"] is True
    assert "tenant-b" not in json.dumps(listed)
    assert (await app.client.get(f"/hosted-machines/{other_id}")).status_code == 404
    refused = await app.client.post(
        f"/hosted-machines/{other_id}/lifecycle", json={"action": "stop", "revision": 1}
    )
    assert refused.status_code == 404
    assert (await machine_of(app.factory, other_id)).desired_state == "running"

    with tenant_scope("tenant-b"):
        listed_there = (await app.client.get("/hosted-machines")).json()
        assert [m["machine_id"] for m in listed_there["machines"]] == [other_id]
        assert listed_there["box_elsewhere"] is True
        assert (
            await app.client.get(f"/hosted-machines/{app.machine_id}")
        ).status_code == 404
        assert (await _lifecycle(app, "stop", 1)).status_code == 404
        stopped = await app.client.post(
            f"/hosted-machines/{other_id}/lifecycle",
            json={"action": "stop", "revision": 1},
        )
        assert stopped.status_code == 200, stopped.text
    assert (await machine_of(app.factory, app.machine_id)).desired_state == "running"
    assert (await machine_of(app.factory, other_id)).desired_state == "stopped"

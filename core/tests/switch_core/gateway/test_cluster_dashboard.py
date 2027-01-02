"""The private cluster's dashboard and self-check intake, against Postgres.

Named by QA's rows in `gateway-eks-deploy-acceptance-tests-qa`: C1-1 who can
read it, C2-1 read only, C3-1 the `private_cluster` flag, C7-1 health,
C10-1 cost, C11-1 self-check, C13-1 cards on their own, C14-2 no personal
data, K-1 the intake, K-5 the migration.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from fastapi import Depends, FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.box_cluster import require_box_cluster
from switch_core.config import SwitchConfig
from switch_core.db.models import (
    HostedOperatorReport,
    HostedPoolBox,
    HostedSelfcheckReport,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.user_store import UserStore
from switch_core.feature_flags import KNOWN_FEATURE_FLAGS, PRIVATE_CLUSTER
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.cluster_dashboard import (
    SELFCHECK_CHECKS,
    SELFCHECK_REASON,
    Cost,
    _Facts,
    build_view,
    forget_cluster_view,
    get_cost_cache,
)
from switch_core.gateway.cluster_dashboard import router as dashboard_router
from switch_core.keys import Keyring
from switch_core.migrations.versions import (
    e7c2a9f4b1d6_hosted_selfcheck_reports as migration,
)
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import tenant_scope
from switch_core.visibility.alerts import Condition, OpenAlert, TargetType
from switch_core.visibility.box_update_now import named_release
from switch_core.visibility.cluster_cost import CostCache, _ce_client
from switch_core.visibility.cluster_report import (
    ClusterNode,
    ClusterReport,
    HeldReport,
    forget_cluster_report,
    keep_cluster_report,
)
from tests.switch_core.hosted_machine_helpers import seed_machine

SECRET = "test:" + "cluster-dashboard-test-secret-" + "0" * 32
KEYRING = Keyring.parse(SECRET, legacy_secret=None)
SELFCHECK = "SYNTHETIC-SELFCHECK-CREDENTIAL-0123456789abcdef"
CONTROLLER = "SYNTHETIC-CONTROLLER-CREDENTIAL-0123456789abcdef"
PROVISIONER = "SYNTHETIC-PROVISIONER-CREDENTIAL-0123456789abcd"
REPO_ROOT = Path(__file__).resolve().parents[4]
SHARED_CHECKS = (
    REPO_ROOT / "deploy" / "self-deploy" / "selfcheck" / "incluster-checks.json"
)


def _config(flags: str = PRIVATE_CLUSTER, **overrides: Any) -> SwitchConfig:
    """A real server config, so the flag is read as the server reads it."""
    return SwitchConfig(  # type: ignore[arg-type]
        db_host="db",
        db_port="5432",
        db_user="postgres",
        db_password="placeholder",  # gitleaks:allow
        db_name="switch",
        id_server_name="switch.local",
        agent_registration_token="token",
        secret_keys=SECRET,
        gateway_admin_email="admin@example.com",
        gateway_admin_password="placeholder",  # gitleaks:allow
        feature_flags_enabled=flags,
        managed_by_console=False,
        **{"hosted_launch_capacity": 100, **overrides},
    )


class _FakeCe:
    """Cost Explorer as boto3 answers it, or refusing."""

    def __init__(
        self, refuse: Exception | None = None, tagged: str | Exception = "123.456"
    ) -> None:
        self.refuse = refuse
        # What a call filtered on the deployment tag answers: an amount, or
        # an error.
        self.tagged = tagged
        self.calls: list[str] = []

    def _check(self, kwargs: dict) -> None:
        if self.refuse is not None:
            raise self.refuse
        if "Filter" in kwargs and isinstance(self.tagged, Exception):
            raise self.tagged

    def get_cost_and_usage(self, **kwargs: Any) -> dict:
        self.calls.append("usage")
        self._check(kwargs)
        amount = self.tagged if "Filter" in kwargs else "500.004"
        return {"ResultsByTime": [{"Total": {"UnblendedCost": {"Amount": amount}}}]}

    def get_cost_forecast(self, **kwargs: Any) -> dict:
        self.calls.append("forecast")
        self._check(kwargs)
        return {"Total": {"Amount": "100.004"}}


async def _org(
    factory: async_sessionmaker[AsyncSession], members: dict[str, tuple[str, str]]
) -> tuple[str, str]:
    """An organization with one workspace and `members` (name -> (workspace
    role, organization role)); returns (organization id, workspace id)."""
    organization_id = f"org-{uuid.uuid4().hex[:8]}"
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with factory() as session:
        session.add(Organization(id=organization_id, slug=organization_id, name="Acme"))
        await session.flush()
        session.add(
            Tenant(
                id=tenant_id,
                slug=tenant_id,
                name="Acme",
                organization_id=organization_id,
            )
        )
        for name, (workspace_role, organization_role) in members.items():
            session.add(
                User(id=name, name=name, email=f"{name}@example.invalid", role="user")
            )
            await session.flush()
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=name, role=workspace_role)
            )
            if organization_role:
                session.add(
                    OrganizationMember(
                        organization_id=organization_id,
                        user_id=name,
                        role=organization_role,
                    )
                )
        await session.commit()
    return organization_id, tenant_id


def _client(
    app: FastAPI, user_id: str | None, tenant_id: str | None
) -> httpx.AsyncClient:
    cookies = {}
    if user_id is not None:
        cookies["switch_auth"] = create_jwt(
            user_id,
            f"{user_id}@example.invalid",
            "user",
            KEYRING,
            tenant_id,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
    )


@pytest.fixture
async def dash(session_factory: async_sessionmaker[AsyncSession]):
    async def _session_dep():
        async with session_factory() as session:
            yield session

    holder = SimpleNamespace(config=_config(), ce=_FakeCe())
    app = FastAPI()
    app.include_router(dashboard_router, dependencies=[Depends(require_box_cluster)])
    app.dependency_overrides[gw_deps.get_session] = _session_dep
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_organization_store] = lambda: (
        OrganizationStore()
    )
    app.dependency_overrides[gw_deps.get_config] = lambda: holder.config
    holder.cost = CostCache(client=lambda: holder.ce)
    app.dependency_overrides[get_cost_cache] = lambda: holder.cost
    app.state.hosted_controller_settings = HostedControllerSettings(
        allowed_tenant_ids=["*"],
        allowed_user_ids=["*"],
        token=CONTROLLER,
        provisioner_token=PROVISIONER,
        selfcheck_token=SELFCHECK,
        agent_api_endpoint="https://switch.example.com/api/agent",
    )
    holder.app = app
    holder.factory = session_factory
    forget_cluster_view()
    forget_cluster_report()
    try:
        yield holder
    finally:
        forget_cluster_view()
        forget_cluster_report()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _results(**states: str) -> list[dict]:
    """Every check passing, but those named (`claimed_devices="fail"`)."""
    out = []
    for check in sorted(SELFCHECK_CHECKS):
        key = check.removeprefix("boxes: ").replace(" ", "_")
        out.append(
            {"check": check, "state": states.get(key, "pass"), "reason": "ok, 2 of 2"}
        )
    return out


def _report(**states: str) -> dict:
    return {"ran_at": datetime.now(UTC).isoformat(), "results": _results(**states)}


async def _post(
    dash, body: Any, token: str = SELFCHECK, **kwargs: Any
) -> httpx.Response:
    async with _client(dash.app, None, None) as client:
        if isinstance(body, (bytes, str)):
            return await client.post(
                "/hosted-selfcheck/report",
                headers={**_bearer(token), "content-type": "application/json"},
                content=body,
                **kwargs,
            )
        return await client.post(
            "/hosted-selfcheck/report", headers=_bearer(token), json=body, **kwargs
        )


async def _stored(factory) -> list[HostedSelfcheckReport]:
    async with factory() as session:
        return list(await session.scalars(select(HostedSelfcheckReport)))


async def _admin_get(dash, members=None) -> tuple[httpx.Response, str]:
    organization_id, tenant_id = await _org(
        dash.factory, members or {"ada": ("admin", "org_admin")}
    )
    user = next(iter(members or {"ada": None}))
    async with _client(dash.app, user, tenant_id) as client:
        return await client.get(f"/org/{organization_id}/cluster"), organization_id


# ── C1-1: who can read it ──


async def test_c1_1_only_an_org_admin_of_that_org_or_the_operator_reads_it(
    dash,
) -> None:
    organization_id, tenant_id = await _org(
        dash.factory,
        {
            "ada": ("admin", "org_admin"),
            "wanda": ("admin", "member"),
            "mo": ("member", "member"),
        },
    )
    other_org, other_tenant = await _org(
        dash.factory, {"oscar": ("admin", "org_admin")}
    )
    async with dash.factory() as session:
        session.add(User(id="op", name="op", email="op@example.invalid", role="admin"))
        await session.flush()
        session.add(TenantMember(tenant_id=tenant_id, user_id="op", role="member"))
        await session.commit()
    path = f"/org/{organization_id}/cluster"
    async with _client(dash.app, "ada", tenant_id) as client:
        assert (await client.get(path)).status_code == 200
    # wanda administers the workspace (`tenant_members.role`) but isn't the
    # organization's admin nor the deployment operator (`users.role`).
    for refused in ("wanda", "mo"):
        async with _client(dash.app, refused, tenant_id) as client:
            assert (await client.get(path)).status_code == 403, refused
    async with _client(dash.app, None, None) as client:
        assert (await client.get(path)).status_code == 401
    # An admin of another organization, asking for this one's id.
    async with _client(dash.app, "oscar", other_tenant) as client:
        answer = await client.get(path)
        assert answer.status_code == 403
        assert "deployment" not in answer.text
        assert (await client.get(f"/org/{other_org}/cluster")).status_code == 200
    async with _client(dash.app, "op", tenant_id) as client:
        assert (await client.get(path)).status_code == 200
        # The operator, too, only for the bound workspace's organization.
        assert (await client.get(f"/org/{other_org}/cluster")).status_code == 403


# ── C2-1: read only ──


async def test_c2_1_the_cluster_route_takes_get_only(dash) -> None:
    organization_id, tenant_id = await _org(
        dash.factory, {"ada": ("admin", "org_admin")}
    )
    path = f"/org/{organization_id}/cluster"
    async with _client(dash.app, "ada", tenant_id) as client:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert (await client.request(method, path)).status_code == 405, method
    paths = {
        (route.path, method)
        for route in dashboard_router.routes
        for method in getattr(route, "methods", ())
    }
    assert paths == {
        ("/org/{org_id}/cluster", "GET"),
        ("/hosted-selfcheck/report", "POST"),
    }


# ── C3-1: hidden without the `private_cluster` flag ──


@pytest.mark.parametrize("flags", ["", "plugins"], ids=["default", "other-flags"])
async def test_c3_1_without_the_flag_both_routes_are_404(dash, flags: str) -> None:
    dash.config = _config(flags)
    assert dash.config.feature_flags[PRIVATE_CLUSTER] is False
    organization_id, tenant_id = await _org(
        dash.factory, {"ada": ("admin", "org_admin")}
    )
    async with _client(dash.app, "ada", tenant_id) as client:
        read = await client.get(f"/org/{organization_id}/cluster")
    posted = await _post(dash, _report())
    for answer in (read, posted):
        assert answer.status_code == 404
        assert answer.json() == {"detail": "Not Found"}
    # Before any authentication: a wrong token is 404 too, not 401.
    assert (await _post(dash, _report(), token="nope")).status_code == 404
    assert await _stored(dash.factory) == []


async def test_c3_1_without_a_box_cluster_both_routes_are_404(
    dash, box_cluster_off
) -> None:
    organization_id, tenant_id = await _org(
        dash.factory, {"ada": ("admin", "org_admin")}
    )
    async with _client(dash.app, "ada", tenant_id) as client:
        assert (await client.get(f"/org/{organization_id}/cluster")).status_code == 404
    assert (await _post(dash, _report())).status_code == 404


def test_c3_1_the_flag_is_known_off_by_default_and_set_by_config_only() -> None:
    """It's read from `FEATURE_FLAGS_ENABLED` at start: the config's
    `feature_flags` is computed from that string, with no setter."""
    assert PRIVATE_CLUSTER in KNOWN_FEATURE_FLAGS
    assert _config("").feature_flags[PRIVATE_CLUSTER] is False
    assert _config("private_cluster").feature_flags[PRIVATE_CLUSTER] is True
    assert isinstance(type(_config()).__dict__["feature_flags"], property)
    assert type(_config()).__dict__["feature_flags"].fset is None


# ── K-1: the intake ──


async def test_k_1_the_intake_takes_its_own_token_only(dash) -> None:
    for token in (CONTROLLER, PROVISIONER, "nope", ""):
        assert (await _post(dash, _report(), token=token)).status_code == 401, token
    assert await _stored(dash.factory) == []
    answer = await _post(dash, _report())
    assert answer.status_code == 200
    assert answer.json() == {"results": len(SELFCHECK_CHECKS)}
    dash.app.state.hosted_controller_settings.selfcheck_token = None
    assert (await _post(dash, _report())).status_code == 401


async def test_k_1_a_non_ascii_authorization_is_refused_not_a_500(dash) -> None:
    for header in ("Bearer caf\u00e9", "\u00ff" * 40, "Bearer " + SELFCHECK + "\u00e9"):
        async with _client(dash.app, None, None) as client:
            answer = await client.post(
                "/hosted-selfcheck/report",
                headers={"Authorization": header.encode("latin-1")},
                json=_report(),
            )
        assert answer.status_code == 401, header
    assert await _stored(dash.factory) == []


async def test_k_1_a_chunked_body_over_64_kib_is_refused_unread(dash) -> None:
    """No Content-Length: the body is read with a cap and refused past it."""
    sent = []

    async def body():
        for _ in range(200):
            sent.append(1)
            yield b" " * 1024

    async with _client(dash.app, None, None) as client:
        answer = await client.post(
            "/hosted-selfcheck/report",
            headers={**_bearer(SELFCHECK), "content-type": "application/json"},
            content=body(),
        )
    assert answer.status_code == 413
    assert await _stored(dash.factory) == []


async def test_k_1_only_the_latest_report_is_kept(dash) -> None:
    assert (await _post(dash, _report())).status_code == 200
    assert (await _post(dash, _report(claimed_devices="fail"))).status_code == 200
    rows = await _stored(dash.factory)
    assert len(rows) == 1
    states = {r["check"]: r["state"] for r in rows[0].results}
    assert states["boxes: claimed devices"] == "fail"


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda b: b["results"][0].update(state="PASS"), id="bad-state"),
        pytest.param(
            lambda b: b["results"][0].update(check="boxes: made up"), id="unknown-check"
        ),
        pytest.param(
            lambda b: b["results"][0].update(reason="<b>x</b>"), id="reason-markup"
        ),
        pytest.param(
            lambda b: b["results"][0].update(reason="x" * 161), id="reason-long"
        ),
        pytest.param(
            lambda b: b["results"][0].update(reason="a\nb"), id="reason-newline"
        ),
        pytest.param(lambda b: b["results"][0].update(words="x"), id="extra-field"),
        pytest.param(lambda b: b.update(extra=1), id="extra-top-level"),
        pytest.param(
            lambda b: b["results"].append(dict(b["results"][0])), id="duplicate"
        ),
        pytest.param(lambda b: b.update(results=[]), id="empty"),
        pytest.param(lambda b: b.update(ran_at="2026-01-01T00:00:00"), id="naive-time"),
        pytest.param(
            lambda b: b.update(
                ran_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
            ),
            id="future",
        ),
    ],
)
async def test_k_1_a_bad_report_is_refused_and_nothing_stored(dash, change) -> None:
    body = _report()
    change(body)
    assert (await _post(dash, body)).status_code == 422
    assert await _stored(dash.factory) == []


async def test_k_1_over_200_results_or_64_kib_is_refused(dash) -> None:
    body = _report()
    body["results"] = body["results"] * 11  # 209
    assert (await _post(dash, body)).status_code == 422
    padded = json.dumps(_report()) + " " * (64 * 1024)
    assert (await _post(dash, padded)).status_code == 413
    assert await _stored(dash.factory) == []


def test_k_1_the_checks_and_reason_rule_match_the_self_checks_own_list() -> None:
    """One list: the self-check ships it, and a drift fails here."""
    # The self-check is on this branch, so a missing list fails here rather than skipping.
    assert SHARED_CHECKS.exists(), f"{SHARED_CHECKS} is missing"
    shared = json.loads(SHARED_CHECKS.read_text())
    assert set(shared["checks"]) == SELFCHECK_CHECKS
    assert len(shared["checks"]) == len(SELFCHECK_CHECKS)
    assert shared["reason_pattern"] == SELFCHECK_REASON


# ── the view: C7-1, C10-1, C11-1, C13-1, C14-2 ──


async def test_c13_1_before_anything_reports_every_card_says_so(dash) -> None:
    """A fresh server: no operator, no self-check, no cluster report. Unknown
    and never run, not a silent green and not a 500."""
    answer, _ = await _admin_get(dash)
    assert answer.status_code == 200
    body = answer.json()
    assert body["health"]["lines"]["server"] == {
        "state": "unknown",
        "reason": "no_report",
    }
    assert body["health"]["lines"]["devices"] == {
        "state": "unknown",
        "reason": "no_report",
    }
    assert body["health"]["lines"]["proxy"] == {
        "state": "unknown",
        "reason": "no_report",
    }
    assert body["health"]["state"] == "unknown"
    assert body["selfcheck"] == {
        "state": "never_run",
        "ran_at": None,
        "failed": [],
        "results": [],
    }
    assert body["devices"]["nodes"] is None
    assert body["version"]["rollout"] == {"target": None, "stage": None, "blocked": []}


async def test_c7_1_c9_1_counts_and_lines_from_what_core_holds(dash) -> None:
    dash.config = _config(
        hosted_pool_size=3,
        hosted_box_ceiling=40,
        hosted_boxes_per_person=2,
        hosted_aws_account_alias="acme-switch",
        hosted_aws_account_last4="0012",
        hosted_aws_region="us-east-2",
        hosted_alert_target_set=True,
        hosted_box_update_mode="automatic",
    )
    owners = {f"owner{n}": ("member", "") for n in range(6)}
    organization_id, tenant_id = await _org(
        dash.factory, {"ada": ("admin", "org_admin"), **owners}
    )
    now = datetime.now(UTC)
    async with dash.factory() as session:
        session.add(
            HostedOperatorReport(
                id="operator",
                capabilities=[],
                seen_at=now,
                rollout={
                    "image": "9a96c01e5c43",
                    "stage": "canary",
                    "blocked": ["waiting_on_canaries"],
                    "image_names": {
                        "9a96c01e5c43": "dev-9a96c01e5c43",
                        "1111aaaa2222": "v1.2",
                    },
                },
            )
        )
        for state in ("waiting", "waiting", "claimed", "requested"):
            session.add(
                HostedPoolBox(id=str(uuid.uuid4()), state=state, requested_at=now)
            )
        await session.commit()
    with tenant_scope(tenant_id):
        async with dash.factory() as session:
            for owner, (state, stop_reason) in zip(
                owners,
                (
                    ("ready", None),
                    ("ready", None),
                    ("provisioning", None),
                    ("stopped", "idle"),
                    ("stopped", "paused"),
                    ("deleted", None),
                ),
                strict=True,
            ):
                machine = await seed_machine(
                    session,
                    owner_id=owner,
                    state=state,
                    desired_state="running",
                    stop_reason=stop_reason,
                    revision=1,
                    backend="box",
                )
                if state == "ready":
                    machine.heartbeat = {
                        "box": {"image": "sha256:1111aaaa2222" + "0" * 52}
                    }
            await session.commit()
    keep_cluster_report(
        ClusterReport(
            nodes=[
                ClusterNode(name="node-a", zone="zone-a", gate="passed"),
                ClusterNode(name="node-b", zone="zone-b", gate="held"),
            ],
            services=[],
        )
    )
    assert (await _post(dash, _report())).status_code == 200
    async with _client(dash.app, "ada", tenant_id) as client:
        body = (await client.get(f"/org/{organization_id}/cluster")).json()
    assert body["deployment"] == {
        "aws_account_alias": "acme-switch",
        "aws_account_last4": "0012",
        "region": "us-east-2",
        "alert_target_set": True,
    }
    assert body["devices"] == {
        "live": 3,
        "asleep": 1,
        "spare_ready": 2,
        "spare_target": 3,
        "ceiling": 40,
        "per_person_limit": 2,
        "nodes": {"box": 2, "ready": 1},
    }
    assert body["health"]["lines"] == {
        "server": {"state": "ok", "reason": None},
        "devices": {"state": "ok", "reason": None},
        "spares": {"state": "warning", "reason": "below_target"},
        "proxy": {"state": "ok", "reason": None},
    }
    assert body["health"]["state"] == "warning"
    assert body["version"]["box_image"] == "v1.2"
    assert body["version"]["update_mode"] == "automatic"
    assert body["version"]["rollout"] == {
        "target": "dev-9a96c01e5c43",
        "stage": "canary",
        "blocked": ["waiting_on_canaries"],
    }
    assert body["selfcheck"]["state"] == "pass"
    assert len(body["selfcheck"]["results"]) == len(SELFCHECK_CHECKS)


def _facts(**overrides: Any) -> _Facts:
    now = datetime.now(UTC)
    base: dict[str, Any] = {
        "operator": HostedOperatorReport(id="operator", capabilities=[], seen_at=now),
        "selfcheck": HostedSelfcheckReport(
            id="cluster", ran_at=now, received_at=now, results=_results()
        ),
        "pool": Counter({"waiting": 2}),
        "boxes": Counter({"live": 1}),
        "running_images": Counter(),
        "alerts": [],
        "cluster": None,
    }
    base.update(overrides)
    return _Facts(**base)


_COST = Cost(
    state="unavailable",
    month_to_date_usd=None,
    forecast_usd=None,
    updated_at=None,
    note="not_connected",
)


def _view(facts: _Facts, **config: Any):
    return build_view(
        facts, _config(**{"hosted_pool_size": 2, **config}), _COST, datetime.now(UTC)
    )


def _alert(
    condition: Condition, target: str = "box-k1-0", minutes: int = 5
) -> OpenAlert:
    return OpenAlert(
        event_id=str(uuid.uuid4()),
        condition=condition,
        target_type=TargetType.BOX,
        target_id=target,
        raised_at=datetime.now(UTC) - timedelta(minutes=minutes),
        figure=None,
    )


def test_c7_1_each_line_and_the_worst_one() -> None:
    old = datetime.now(UTC) - timedelta(minutes=11)
    stale = _view(
        _facts(
            operator=HostedOperatorReport(id="operator", capabilities=[], seen_at=old)
        )
    )
    assert stale.health.lines.server.model_dump() == {
        "state": "critical",
        "reason": "operator_report_stale",
    }
    assert stale.health.state == "critical"

    now = datetime.now(UTC)
    failed = _facts(
        selfcheck=HostedSelfcheckReport(
            id="cluster",
            ran_at=now,
            received_at=now,
            results=_results(claimed_devices="fail"),
        )
    )
    assert _view(failed).health.lines.devices.model_dump() == {
        "state": "critical",
        "reason": "claimed_not_running",
    }

    warned = _view(_facts(alerts=[_alert(Condition.BOX_RESTARTS)]))
    assert warned.health.lines.devices.model_dump() == {
        "state": "warning",
        "reason": "alert_open",
    }
    critical = _view(_facts(alerts=[_alert(Condition.BOX_UPDATE_STUCK)]))
    assert critical.health.lines.devices.model_dump() == {
        "state": "critical",
        "reason": "alert_open",
    }

    assert _view(_facts(pool=Counter())).health.lines.spares.model_dump() == {
        "state": "critical",
        "reason": "none_ready",
    }
    assert (
        _view(_facts(pool=Counter({"waiting": 1}))).health.lines.spares.reason
        == "below_target"
    )
    assert (
        _view(_facts(pool=Counter()), hosted_pool_size=0).health.lines.spares.state
        == "ok"
    )

    for check in ("web_proxy_(squid)", "egress_lists", "network_rules_enforced"):
        proxy = _facts(
            selfcheck=HostedSelfcheckReport(
                id="cluster",
                ran_at=now,
                received_at=now,
                results=_results(**{check: "fail"}),
            )
        )
        assert _view(proxy).health.lines.proxy.model_dump() == {
            "state": "critical",
            "reason": "selfcheck_failed",
        }, check
    squid_short = _alert(Condition.SERVICE_SHORT, target="squid")
    assert _view(_facts(alerts=[squid_short])).health.lines.proxy.reason == "alert_open"
    coredns_short = _alert(Condition.SERVICE_SHORT, target="coredns")
    assert _view(_facts(alerts=[coredns_short])).health.lines.proxy.state == "ok"

    healthy = _view(_facts())
    assert healthy.health.state == "ok"
    assert {
        line.state
        for line in (
            healthy.health.lines.server,
            healthy.health.lines.devices,
            healthy.health.lines.spares,
            healthy.health.lines.proxy,
        )
    } == {"ok"}


def test_c7_1_any_failed_check_makes_health_critical_even_with_no_line() -> None:
    """QA's case: a failed check no line reads (sandbox runtime) leaves every
    line green, and `health.state` is still critical."""
    now = datetime.now(UTC)
    for check in ("sandbox_runtime", "safety_rules", "device_disk_StorageClass"):
        view = _view(
            _facts(
                selfcheck=HostedSelfcheckReport(
                    id="cluster",
                    ran_at=now,
                    received_at=now,
                    results=_results(**{check: "fail"}),
                )
            )
        )
        lines = view.health.lines
        assert {
            lines.server.state,
            lines.devices.state,
            lines.spares.state,
            lines.proxy.state,
        } == {"ok"}, check
        assert view.health.state == "critical", check
    warned = _view(
        _facts(
            selfcheck=HostedSelfcheckReport(
                id="cluster",
                ran_at=now,
                received_at=now,
                results=_results(sandbox_runtime="warn"),
            )
        )
    )
    assert warned.health.state == "ok"


def test_c7_1_open_alerts_raise_health_even_with_no_line() -> None:
    """QA's case: A4 (critical) and A27 (warning) map to no line; the lines
    stay green, and `health.state` still says what the alerts say."""
    critical = _view(_facts(alerts=[_alert(Condition.MACHINE_MEMORY, "node-a")]))
    lines = critical.health.lines
    assert {
        lines.server.state,
        lines.devices.state,
        lines.spares.state,
        lines.proxy.state,
    } == {"ok"}
    assert critical.health.state == "critical"
    warned = _view(
        _facts(alerts=[_alert(Condition.BOX_MAP_NEAR_CEILING, "box_map_80")])
    )
    assert warned.health.state == "warning"
    assert _view(_facts()).health.state == "ok"


def test_c7_1_alerts_grouped_by_id_with_count_and_since() -> None:
    view = _view(
        _facts(
            alerts=[
                _alert(Condition.BOX_RESTARTS, "box-k1-1", minutes=3),
                _alert(Condition.BOX_RESTARTS, "box-k1-2", minutes=9),
                _alert(Condition.SERVICE_SHORT, "squid", minutes=1),
            ]
        )
    )
    groups = [g.model_dump() for g in view.health.alerts]
    assert [(g["id"], g["severity"], g["count"]) for g in groups] == [
        ("A6", "critical", 1),
        ("A2", "warning", 2),
    ]
    assert groups[1]["since"] < groups[0]["since"]


def test_c11_1_failed_lists_fails_and_results_keep_warn_and_info() -> None:
    now = datetime.now(UTC)
    view = _view(
        _facts(
            selfcheck=HostedSelfcheckReport(
                id="cluster",
                ran_at=now,
                received_at=now,
                results=_results(
                    reaper="fail", spare_devices="warn", device_machines="info"
                ),
            )
        )
    )
    assert view.selfcheck.state == "fail"
    assert [line.check for line in view.selfcheck.failed] == ["boxes: reaper"]
    states = {line.check: line.state for line in view.selfcheck.results}
    assert states["boxes: spare devices"] == "warn"
    assert states["boxes: device machines"] == "info"


def test_c13_1_an_old_operator_report_without_rollout_still_renders() -> None:
    view = _view(
        _facts(
            operator=HostedOperatorReport(
                id="operator", capabilities=[], seen_at=datetime.now(UTC), rollout=None
            )
        )
    )
    assert view.version.rollout.model_dump() == {
        "target": None,
        "stage": None,
        "blocked": [],
    }
    assert view.version.box_image is None


def test_c13_1_an_old_cluster_report_is_not_shown_as_current() -> None:
    report = ClusterReport(
        nodes=[ClusterNode(name="n", zone="z", gate="passed")], services=[]
    )
    fresh = HeldReport(report=report, received_at=datetime.now(UTC))
    old = HeldReport(
        report=report, received_at=datetime.now(UTC) - timedelta(minutes=5)
    )
    assert _view(_facts(cluster=fresh)).devices.nodes is not None
    assert _view(_facts(cluster=old)).devices.nodes is None


# ── C10-1: cost ──


async def test_c10_1_cost_unavailable_sends_null_amounts_never_zero(dash) -> None:
    dash.config = _config(cluster_cost_deployment_tag="acme")
    dash.ce = _FakeCe(
        refuse=ClientError(
            {"Error": {"Code": "AccessDeniedException"}}, "GetCostAndUsage"
        )
    )
    answer, _ = await _admin_get(dash)
    assert answer.json()["cost"]["state"] == "unavailable"
    assert answer.json()["cost"]["month_to_date_usd"] is None
    assert answer.json()["cost"]["forecast_usd"] is None
    assert answer.json()["cost"]["note"] == "no_permission"
    assert '"month_to_date_usd":null' in answer.text


async def test_c10_1_cost_is_the_deployments_own_then_the_accounts(dash) -> None:
    dash.config = _config(cluster_cost_deployment_tag="acme")
    answer, _ = await _admin_get(dash)
    cost = answer.json()["cost"]
    assert (cost["state"], cost["month_to_date_usd"], cost["note"]) == (
        "ok",
        123.46,
        None,
    )
    assert cost["forecast_usd"] in (None, 223.46)  # None on a month's last day
    assert cost["updated_at"] is not None


@pytest.mark.parametrize(
    "tagged",
    [
        pytest.param("0", id="tag-not-activated"),
        pytest.param(
            ClientError({"Error": {"Code": "ValidationException"}}, "GetCostAndUsage"),
            id="tag-refused",
        ),
    ],
)
async def test_c10_1_falls_back_to_the_whole_account_said_as_such(tagged) -> None:
    cache = CostCache(client=lambda: _FakeCe(tagged=tagged))
    reading = await cache.reading("acme")
    assert (reading.state, reading.note, reading.month_to_date_usd) == (
        "account_wide",
        "account_wide",
        500.0,
    )


async def test_c10_1_a_server_naming_no_tag_never_calls_aws(dash) -> None:
    """Not a private cluster's: unavailable, and Cost Explorer is never
    asked (it's charged per request)."""
    answer, _ = await _admin_get(dash)
    cost = answer.json()["cost"]
    assert (cost["state"], cost["note"], cost["month_to_date_usd"]) == (
        "unavailable",
        "not_connected",
        None,
    )
    assert dash.ce.calls == []


async def test_c10_1_unavailable_is_retried_after_5_minutes_ok_kept_6h() -> None:
    """A failed read (no identity yet, a throttle) is asked again 5 minutes
    later, not 6 hours; a good one is kept 6 hours."""
    ce = _FakeCe(refuse=NoCredentialsError())
    clock = [datetime(2026, 12, 10, tzinfo=UTC)]
    cache = CostCache(client=lambda: ce, now=lambda: clock[0])
    reading = await cache.reading("acme")
    assert (reading.state, reading.note, reading.month_to_date_usd) == (
        "unavailable",
        "not_connected",
        None,
    )
    calls = len(ce.calls)
    clock[0] += timedelta(minutes=4)
    assert (await cache.reading("acme")).state == "unavailable"
    assert len(ce.calls) == calls
    ce.refuse = None
    clock[0] += timedelta(minutes=2)
    assert (await cache.reading("acme")).state == "ok"
    calls = len(ce.calls)
    clock[0] += timedelta(hours=5)
    assert (await cache.reading("acme")).state == "ok"
    assert len(ce.calls) == calls
    clock[0] += timedelta(hours=2)
    await cache.reading("acme")
    assert len(ce.calls) > calls


async def test_c10_1_a_slow_cost_read_never_holds_up_the_page(dash) -> None:
    """Cost Explorer hangs: the page answers in about the cost wait, with
    everything else in it, and the read, once done, shows on the next one."""
    release = threading.Event()
    slow = _FakeCe()
    original = slow.get_cost_and_usage

    def hang(**kwargs: Any) -> dict:
        release.wait(10)
        return original(**kwargs)

    slow.get_cost_and_usage = hang  # type: ignore[method-assign]
    dash.ce = slow
    dash.cost = CostCache(client=lambda: dash.ce, wait_for=timedelta(seconds=0.2))
    dash.config = _config(cluster_cost_deployment_tag="acme")
    organization_id, tenant_id = await _org(
        dash.factory, {"ada": ("admin", "org_admin")}
    )
    async with _client(dash.app, "ada", tenant_id) as client:
        started = time.monotonic()
        first = await client.get(f"/org/{organization_id}/cluster")
        assert time.monotonic() - started < 3
        assert first.status_code == 200
        # Slow, not disconnected: nothing is known yet, and it says so.
        assert first.json()["cost"] == {
            "state": "unavailable",
            "month_to_date_usd": None,
            "forecast_usd": None,
            "updated_at": None,
            "note": "loading",
        }
        assert first.json()["devices"]["ceiling"] == 50
        # A second admin meanwhile isn't held up either, and starts no second read.
        second = await client.get(f"/org/{organization_id}/cluster")
        assert second.json()["cost"]["note"] == "loading"
        release.set()
        for _ in range(50):
            await asyncio.sleep(0.05)
            third = await client.get(f"/org/{organization_id}/cluster")
            if third.json()["cost"]["state"] == "ok":
                break
        assert third.json()["cost"]["state"] == "ok"
    assert slow.calls.count("usage") == 1


async def test_c10_1_an_unexpected_error_in_the_read_is_kept_as_unavailable() -> None:
    """The client itself raising something unforeseen: unavailable, kept, and
    the background read never fails unretrieved."""

    def broken() -> Any:
        raise RuntimeError("unforeseen")

    cache = CostCache(client=broken)
    reading = await cache.reading("acme")
    assert (reading.state, reading.note) == ("unavailable", "not_connected")
    assert cache._refreshing is not None
    assert cache._refreshing[1].done()
    assert cache._refreshing[1].exception() is None


def test_c10_1_cost_explorer_calls_time_out_in_5s_with_2_attempts() -> None:
    config = _ce_client().meta.config
    assert (config.connect_timeout, config.read_timeout) == (5, 5)
    assert config.retries["total_max_attempts"] == 2


# ── C14-2: no personal data ──


async def test_c14_2_the_response_carries_no_personal_data(dash) -> None:
    dash.config = _config(
        hosted_aws_account_alias="acme-switch",
        hosted_aws_account_last4="9012",
        cluster_cost_deployment_tag="acme",
    )
    answer, _ = await _admin_get(dash, {"ada.lovelace": ("admin", "org_admin")})
    assert (await _post(dash, _report())).status_code == 200
    text_ = answer.text
    assert "ada" not in text_.lower()
    assert "@" not in text_
    assert "example" not in text_
    assert not re.search(r"\d{12}", text_)
    assert "tenant-" not in text_ and "org-" not in text_


def test_c14_2_only_the_last_4_digits_are_accepted() -> None:
    with pytest.raises(ValueError):
        _config(hosted_aws_account_last4="123456789012")
    with pytest.raises(ValueError):
        _config(hosted_box_update_mode="sometimes")


# ── the 60 s cache ──


async def test_the_view_is_kept_a_minute_but_a_new_self_check_shows_at_once(
    dash,
) -> None:
    organization_id, tenant_id = await _org(
        dash.factory, {"ada": ("admin", "org_admin")}
    )
    async with _client(dash.app, "ada", tenant_id) as client:
        first = (await client.get(f"/org/{organization_id}/cluster")).json()
        assert first["selfcheck"]["state"] == "never_run"
        assert (await _post(dash, _report(reaper="fail"))).status_code == 200
        second = (await client.get(f"/org/{organization_id}/cluster")).json()
        assert second["selfcheck"]["state"] == "fail"
        third = (await client.get(f"/org/{organization_id}/cluster")).json()
        assert third["generated_at"] == second["generated_at"]


# ── K-5: the migration ──


async def test_k_5_the_table_is_global_and_holds_no_tenant(session_factory) -> None:
    async with session_factory() as session:
        columns = set(
            (
                await session.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'hosted_selfcheck_reports'"
                    )
                )
            ).scalars()
        )
    assert columns == {"id", "ran_at", "received_at", "results"}


def test_k_5_the_migration_is_expand_only() -> None:
    assert migration.expand_only is True
    assert migration.down_revision == "f4b8d1e2a9c3"


# ── C8-1: the devices' release, by name ──

HEX = "79f390b9" + "a" * 56


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(
            f"123456789012.dkr.ecr.us-east-2.amazonaws.com/box@sha256:{HEX}",
            id="ecr-ref",
        ),
        pytest.param(f"ghcr.io/example/box@sha256:{HEX}", id="ghcr-ref"),
        pytest.param(f"sha256:{HEX}", id="sha256-hex"),
        pytest.param(HEX, id="bare-hex"),
        pytest.param(HEX[:12], id="short-hex"),
    ],
)
@pytest.mark.parametrize(
    "key",
    [
        pytest.param(f"sha256:{HEX}", id="key-sha256"),
        pytest.param(f"ghcr.io/example/box@sha256:{HEX}", id="key-full-ref"),
    ],
)
def test_c8_1_a_release_is_named_however_its_digest_is_written(image, key) -> None:
    names = {key: "2026.12.0-dev.9a96c01", f"sha256:{'b' * 64}": "2026.11.2"}
    assert named_release(names, image) == "2026.12.0-dev.9a96c01"
    assert named_release(names, f"sha256:{'c' * 64}") is None
    assert named_release(names, "") is None
    # Shorter than the operator's 12-hex short form: could match two releases.
    assert named_release(names, HEX[:11]) is None
    assert named_release({f"sha256:{HEX[:11]}": "x"}, HEX) is None
    # QA's case: two releases sharing a short form name neither.
    twins = {
        f"sha256:{HEX[:12]}{'a' * 52}": "one",
        f"sha256:{HEX[:12]}{'b' * 52}": "two",
    }
    assert named_release(twins, HEX[:12]) is None
    assert named_release(twins, "7") is None


def test_c8_1_the_devices_show_the_release_most_of_them_run() -> None:
    """The operator names images by `sha256:<hex>`; boxes report a full ref."""
    now = datetime.now(UTC)
    operator = HostedOperatorReport(
        id="operator",
        capabilities=[],
        seen_at=now,
        rollout={
            "image": HEX[:12],
            "stage": "done",
            "blocked": [],
            "image_names": {f"sha256:{HEX}": "2026.12.0-dev.9a96c01"},
        },
    )
    running = Counter({f"registry.example/box@sha256:{HEX}": 2})
    view = _view(_facts(operator=operator, running_images=running))
    assert view.version.box_image == "2026.12.0-dev.9a96c01"
    assert "sha256" not in view.model_dump_json()

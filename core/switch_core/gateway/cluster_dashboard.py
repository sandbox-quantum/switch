"""The cluster dashboard of a private Switch (one a customer installs into
their own AWS with the switch-server package): how the server and its box
cluster stand, for the organization's admins, read only.

Two routes, both only where the `private_cluster` feature flag is on (set by
the switch-server chart alone, from config) and a box cluster runs; anywhere
else both answer exactly as a route that doesn't exist:

- `GET /org/{org_id}/cluster`: counts, states and fixed codes, for an
  `org_admin` of `org_id` (the bound workspace's organization) or the
  platform operator. No person's name, e-mail, room or box is in it, and of
  the AWS account only its alias and last 4 digits, from config.
- `POST /hosted-selfcheck/report`: the box cluster's hourly self-check posts
  its latest result, on a bearer of its own (`selfcheck_token`) that reaches
  nothing else. Fixed check names, fixed states and short reasons of plain
  words only; only the latest report is kept.
"""

from __future__ import annotations

import asyncio
import secrets
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, get_args

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.config import SwitchConfig
from switch_core.db.models import (
    CloudMachine,
    HostedOperatorReport,
    HostedSelfcheckReport,
    Tenant,
    User,
    require_tenant_id,
)
from switch_core.db.stores import hosted_pool_store
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.user_store import UserStore
from switch_core.feature_flags import PRIVATE_CLUSTER
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_config,
    get_organization_store,
    get_session,
    get_session_factory,
    get_user_store,
)
from switch_core.gateway.hosted_controller import _refuse
from switch_core.gateway.hosted_machines import controller_settings
from switch_core.gateway.organizations import organization_access
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import no_tenant
from switch_core.version import switch_core_version
from switch_core.visibility.alerts import (
    ALERT_ID,
    SEVERITY,
    Condition,
    OpenAlert,
    open_alerts,
)
from switch_core.visibility.box_update_now import BOX_KEY, named_release
from switch_core.visibility.cluster_cost import CostCache, process_cost_cache
from switch_core.visibility.cluster_report import HeldReport, latest_cluster_report

SelfcheckCheck = Literal[
    "boxes: box operator",
    "boxes: box workers",
    "boxes: reaper",
    "boxes: remover",
    "boxes: egress lists",
    "boxes: web proxy (squid)",
    "boxes: node autoscaler",
    "boxes: device machines",
    "boxes: sandbox runtime",
    "boxes: safety rules",
    "boxes: list box-map",
    "boxes: list pool-map",
    "boxes: list box-owners",
    "boxes: list box-removals",
    "boxes: network rules enforced",
    "boxes: device disk StorageClass",
    "boxes: spare devices",
    "boxes: claimed devices",
    "boxes: box server answers enrolment",
]
# The self-check's in-cluster checks, exactly as it names them. The self-check
# ships the same list (`deploy/self-deploy/selfcheck/incluster-checks.json`),
# and a test holds the two equal, so a new check is never silently refused.
SELFCHECK_CHECKS: frozenset[str] = frozenset(get_args(SelfcheckCheck))
# A result's reason: plain words, no character that could carry markup, no
# newlines. The self-check writes fixed sentences with counts.
SELFCHECK_REASON = r"^[A-Za-z0-9 .,:;()/%+_'-]{0,160}$"
SELFCHECK_MAX_RESULTS = 200
SELFCHECK_MAX_BYTES = 64 * 1024
# A report claiming to be from further ahead than this is refused: the job's
# clock is wrong, and the dashboard would call a stale result fresh.
SELFCHECK_CLOCK_SKEW = timedelta(minutes=10)
SELFCHECK_ROW = "cluster"

CLAIMED_DEVICES = "boxes: claimed devices"
PROXY_CHECKS = frozenset(
    {"boxes: web proxy (squid)", "boxes: egress lists", "boxes: network rules enforced"}
)
# Device alerts: each about one person's box, so the devices line, not
# the cluster's own.
DEVICE_ALERTS = (
    Condition.BOX_EVICTED,
    Condition.BOX_RESTARTS,
    Condition.BOX_UPDATE_STUCK,
    Condition.BOX_ROLLBACK_FAILED,
    Condition.BOX_NO_ROOM_GAVE_UP,
    Condition.BOX_STUCK_LEFT_FOR_A_PERSON,
)
PROXY_SERVICE = "squid"

# Past this the operator has missed 20 of its 30-second reports.
OPERATOR_STALE_AFTER = timedelta(minutes=10)
# The cluster report (nodes) is sent every 30 s; past this it isn't shown.
CLUSTER_REPORT_STALE_AFTER = timedelta(minutes=2)
CACHE_FOR = timedelta(seconds=60)

State = Literal["ok", "warning", "critical", "unknown"]
_WORST: Mapping[str, int] = {"ok": 0, "unknown": 1, "warning": 2, "critical": 3}


async def require_private_cluster(
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> None:
    """Without the `private_cluster` flag both routes answer as a route that
    doesn't exist, before any authentication or work."""
    if not config.feature_flags.get(PRIVATE_CLUSTER, False):
        raise HTTPException(404, "Not Found")


router = APIRouter(dependencies=[Depends(require_private_cluster)])


# ── the self-check intake ──


class SelfcheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check: SelfcheckCheck
    state: Literal["pass", "fail", "warn", "info"]
    reason: str = Field(pattern=SELFCHECK_REASON, max_length=160)


class SelfcheckReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ran_at: AwareDatetime
    results: list[SelfcheckResult] = Field(
        min_length=1, max_length=SELFCHECK_MAX_RESULTS
    )


async def selfcheck_session(
    request: Request,
    settings: Annotated[HostedControllerSettings, Depends(controller_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """Authenticate the self-check, on a session with no tenant bound. With no
    `selfcheck_token` configured, every call is refused."""
    supplied = request.headers.get("authorization", "")
    token = settings.selfcheck_token
    # Compared as bytes: `compare_digest` refuses a `str` with any character
    # outside ASCII with a TypeError, which would answer 500, not 401.
    if token is None or not secrets.compare_digest(
        supplied.encode(), ("Bearer " + token.get_secret_value()).encode()
    ):
        _refuse(request, supplied, route="hosted_selfcheck")
    with no_tenant():
        async with factory() as session:
            yield session


async def _report_body(request: Request) -> SelfcheckReport:
    declared = request.headers.get("content-length")
    if (
        declared is not None
        and declared.isdigit()
        and int(declared) > SELFCHECK_MAX_BYTES
    ):
        raise HTTPException(413, "The report is over 64 KiB.")
    # Read with a cap, so a body with no Content-Length (chunked) is never
    # held whole past the limit.
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > SELFCHECK_MAX_BYTES:
            raise HTTPException(413, "The report is over 64 KiB.")
    try:
        report = SelfcheckReport.model_validate_json(bytes(raw))
    except ValidationError as error:
        raise RequestValidationError(error.errors(include_url=False)) from None
    checks = [result.check for result in report.results]
    if len(checks) != len(set(checks)):
        raise HTTPException(422, "Each check may appear once.")
    if report.ran_at > datetime.now(UTC) + SELFCHECK_CLOCK_SKEW:
        raise HTTPException(422, "ran_at is in the future.")
    return report


class SelfcheckReceived(BaseModel):
    results: int


@router.post("/hosted-selfcheck/report")
async def receive_selfcheck(
    request: Request,
    session: Annotated[AsyncSession, Depends(selfcheck_session)],
) -> SelfcheckReceived:
    """Keep the self-check's latest report, replacing the one before."""
    report = await _report_body(request)
    now = datetime.now(UTC)
    results = [result.model_dump() for result in report.results]
    await session.execute(
        insert(HostedSelfcheckReport)
        .values(
            id=SELFCHECK_ROW, ran_at=report.ran_at, received_at=now, results=results
        )
        .on_conflict_do_update(
            index_elements=[HostedSelfcheckReport.id],
            set_={"ran_at": report.ran_at, "received_at": now, "results": results},
        )
    )
    await session.commit()
    forget_cluster_view()
    return SelfcheckReceived(results=len(results))


# ── the dashboard ──


class Line(BaseModel):
    state: State
    reason: str | None


class HealthLines(BaseModel):
    server: Line
    devices: Line
    spares: Line
    proxy: Line


class AlertGroup(BaseModel):
    id: str
    severity: Literal["warning", "critical"]
    count: int
    since: datetime


class Health(BaseModel):
    state: State
    lines: HealthLines
    alerts: list[AlertGroup]


class Deployment(BaseModel):
    aws_account_alias: str | None
    aws_account_last4: str | None
    region: str | None
    alert_target_set: bool


class Rollout(BaseModel):
    target: str | None
    stage: str | None
    blocked: list[str]


class Version(BaseModel):
    core: str | None
    box_image: str | None
    update_mode: Literal["pinned", "automatic"]
    rollout: Rollout


class Nodes(BaseModel):
    box: int
    ready: int


class Devices(BaseModel):
    live: int
    asleep: int
    spare_ready: int
    spare_target: int
    ceiling: int
    per_person_limit: int
    # None while the operator's cluster report is missing or old.
    nodes: Nodes | None


class Cost(BaseModel):
    state: Literal["ok", "account_wide", "unavailable"]
    month_to_date_usd: float | None
    forecast_usd: float | None
    updated_at: datetime | None
    note: Literal["not_connected", "no_permission", "account_wide", "loading"] | None


class SelfcheckLine(BaseModel):
    check: str
    reason: str


class SelfcheckFullLine(BaseModel):
    check: str
    state: Literal["pass", "fail", "warn", "info"]
    reason: str


class Selfcheck(BaseModel):
    state: Literal["pass", "fail", "never_run"]
    ran_at: datetime | None
    failed: list[SelfcheckLine]
    results: list[SelfcheckFullLine]


class ClusterView(BaseModel):
    generated_at: datetime
    deployment: Deployment
    health: Health
    version: Version
    devices: Devices
    cost: Cost
    selfcheck: Selfcheck


@dataclass(frozen=True)
class _Facts:
    """What the view is made from, read in one go."""

    operator: HostedOperatorReport | None
    selfcheck: HostedSelfcheckReport | None
    pool: Counter[str]
    boxes: Counter[str]
    running_images: Counter[str]
    alerts: list[OpenAlert]
    cluster: HeldReport | None


_BOX_LIVE = ("queued", "provisioning", "ready", "stopping")


async def _facts(session: AsyncSession, now: datetime) -> _Facts:
    operator = await session.get(HostedOperatorReport, "operator")
    selfcheck = await session.get(HostedSelfcheckReport, SELFCHECK_ROW)
    pool = await hosted_pool_store.counts(session)
    rows = (
        await session.execute(
            select(CloudMachine.state, CloudMachine.stop_reason, func.count())
            .where(CloudMachine.backend == "box", CloudMachine.state != "deleted")
            .group_by(CloudMachine.state, CloudMachine.stop_reason)
        )
    ).all()
    boxes: Counter[str] = Counter()
    for state, stop_reason, count in rows:
        if state in _BOX_LIVE:
            boxes["live"] += count
        elif state == "stopped" and stop_reason == "idle":
            boxes["asleep"] += count
    images: Counter[str] = Counter()
    for (heartbeat,) in (
        await session.execute(
            select(CloudMachine.heartbeat).where(
                CloudMachine.backend == "box", CloudMachine.state == "ready"
            )
        )
    ).all():
        image = ((heartbeat or {}).get(BOX_KEY) or {}).get("image")
        if isinstance(image, str):
            images[image] += 1
    return _Facts(
        operator=operator,
        selfcheck=selfcheck,
        pool=pool,
        boxes=boxes,
        running_images=images,
        alerts=await open_alerts(session),
        cluster=latest_cluster_report(),
    )


def _selfcheck_states(facts: _Facts) -> dict[str, str]:
    if facts.selfcheck is None:
        return {}
    return {
        result["check"]: result["state"]
        for result in facts.selfcheck.results
        if isinstance(result, dict)
    }


def _worst(*lines: Line) -> State:
    return max((line.state for line in lines), key=lambda state: _WORST[state])


def _server_line(facts: _Facts, now: datetime) -> Line:
    if facts.operator is None:
        return Line(state="unknown", reason="no_report")
    if now - facts.operator.seen_at > OPERATOR_STALE_AFTER:
        return Line(state="critical", reason="operator_report_stale")
    return Line(state="ok", reason=None)


def _alerts_of(facts: _Facts, conditions: tuple[Condition, ...]) -> list[OpenAlert]:
    return [alert for alert in facts.alerts if alert.condition in conditions]


def _devices_line(facts: _Facts, checks: Mapping[str, str]) -> Line:
    if checks.get(CLAIMED_DEVICES) == "fail":
        return Line(state="critical", reason="claimed_not_running")
    open_now = _alerts_of(facts, DEVICE_ALERTS)
    if open_now:
        critical = any(SEVERITY[alert.condition] == "critical" for alert in open_now)
        return Line(state="critical" if critical else "warning", reason="alert_open")
    if CLAIMED_DEVICES not in checks:
        return Line(state="unknown", reason="no_report")
    return Line(state="ok", reason=None)


def _spares_line(ready: int, target: int) -> Line:
    if target > 0 and ready == 0:
        return Line(state="critical", reason="none_ready")
    if ready < target:
        return Line(state="warning", reason="below_target")
    return Line(state="ok", reason=None)


def _proxy_line(facts: _Facts, checks: Mapping[str, str]) -> Line:
    if any(checks.get(name) == "fail" for name in PROXY_CHECKS):
        return Line(state="critical", reason="selfcheck_failed")
    if any(
        alert.target_id == PROXY_SERVICE
        for alert in _alerts_of(facts, (Condition.SERVICE_SHORT,))
    ):
        return Line(state="critical", reason="alert_open")
    if not PROXY_CHECKS & checks.keys():
        return Line(state="unknown", reason="no_report")
    return Line(state="ok", reason=None)


def _alerts_line(alerts: list[OpenAlert]) -> Line:
    severities = {SEVERITY[alert.condition] for alert in alerts}
    if "critical" in severities:
        return Line(state="critical", reason=None)
    if severities:
        return Line(state="warning", reason=None)
    return Line(state="ok", reason=None)


def _alert_groups(alerts: list[OpenAlert]) -> list[AlertGroup]:
    grouped: dict[Condition, list[OpenAlert]] = {}
    for alert in alerts:
        grouped.setdefault(alert.condition, []).append(alert)
    groups = [
        AlertGroup(
            id=ALERT_ID[condition],
            severity="critical" if SEVERITY[condition] == "critical" else "warning",
            count=len(found),
            since=min(alert.raised_at for alert in found),
        )
        for condition, found in grouped.items()
    ]
    return sorted(
        groups, key=lambda g: (g.severity != "critical", int(g.id.removeprefix("A")))
    )


def _names(operator: HostedOperatorReport | None) -> dict[str, str]:
    names = ((operator.rollout or {}) if operator is not None else {}).get(
        "image_names"
    )
    return {
        digest: name
        for digest, name in (names.items() if isinstance(names, dict) else [])
        if isinstance(digest, str) and isinstance(name, str)
    }


def _version(facts: _Facts, config: SwitchConfig) -> Version:
    names = _names(facts.operator)
    rollout = (facts.operator.rollout if facts.operator is not None else None) or {}
    stage = rollout.get("stage") if isinstance(rollout.get("stage"), str) else None
    target_digest = (
        rollout.get("image") if isinstance(rollout.get("image"), str) else None
    )
    target = named_release(names, target_digest) if target_digest else None
    # The release most running boxes are on, by its name only: a digest is
    # never shown.
    running = next(
        (
            name
            for image, _ in facts.running_images.most_common()
            if (name := named_release(names, image)) is not None
        ),
        None,
    )
    blocked = rollout.get("blocked")
    return Version(
        core=switch_core_version(),
        box_image=running or (target if stage in ("done", "idle") else None),
        update_mode=config.hosted_box_update_mode,
        rollout=Rollout(
            target=target if stage not in (None, "done", "idle") else None,
            stage=stage,
            blocked=[b for b in blocked if isinstance(b, str)]
            if isinstance(blocked, list)
            else [],
        ),
    )


def _nodes(cluster: HeldReport | None, now: datetime) -> Nodes | None:
    if cluster is None or now - cluster.received_at > CLUSTER_REPORT_STALE_AFTER:
        return None
    nodes = cluster.report.nodes
    return Nodes(box=len(nodes), ready=sum(node.gate == "passed" for node in nodes))


def _selfcheck(row: HostedSelfcheckReport | None) -> Selfcheck:
    if row is None:
        return Selfcheck(state="never_run", ran_at=None, failed=[], results=[])
    results = [SelfcheckFullLine.model_validate(result) for result in row.results]
    failed = [
        SelfcheckLine(check=result.check, reason=result.reason)
        for result in results
        if result.state == "fail"
    ]
    return Selfcheck(
        state="fail" if failed else "pass",
        ran_at=row.ran_at,
        failed=failed,
        results=results,
    )


def build_view(
    facts: _Facts, config: SwitchConfig, cost: Cost, now: datetime
) -> ClusterView:
    checks = _selfcheck_states(facts)
    spare_ready = facts.pool.get("waiting", 0)
    lines = HealthLines(
        server=_server_line(facts, now),
        devices=_devices_line(facts, checks),
        spares=_spares_line(spare_ready, config.hosted_pool_size),
        proxy=_proxy_line(facts, checks),
    )
    return ClusterView(
        generated_at=now,
        deployment=Deployment(
            aws_account_alias=config.hosted_aws_account_alias,
            aws_account_last4=config.hosted_aws_account_last4,
            region=config.hosted_aws_region,
            alert_target_set=config.hosted_alert_target_set,
        ),
        health=Health(
            state=_worst(
                lines.server,
                lines.devices,
                lines.spares,
                lines.proxy,
                # Any failed check is critical overall, those no line reads
                # (sandbox runtime, safety rules, StorageClass…) included.
                Line(state="critical", reason=None)
                if "fail" in checks.values()
                else Line(state="ok", reason=None),
                # So is any open alert, by its severity, whether or not a line
                # reads it: the state never says less than the alerts listed.
                _alerts_line(facts.alerts),
            ),
            lines=lines,
            alerts=_alert_groups(facts.alerts),
        ),
        version=_version(facts, config),
        devices=Devices(
            live=facts.boxes.get("live", 0),
            asleep=facts.boxes.get("asleep", 0),
            spare_ready=spare_ready,
            spare_target=config.hosted_pool_size,
            ceiling=config.hosted_box_ceiling,
            per_person_limit=config.hosted_boxes_per_person,
            nodes=_nodes(facts.cluster, now),
        ),
        cost=cost,
        selfcheck=_selfcheck(facts.selfcheck),
    )


_view_lock = asyncio.Lock()
_kept_view: ClusterView | None = None


def forget_cluster_view() -> None:
    """Drop the kept view: a new self-check shows at once, and tests start
    clean."""
    global _kept_view
    _kept_view = None


# The kept view's cost until it's merged in: every answer carries the cost
# cache's own reading, read outside the view lock.
_COST_PENDING = Cost(
    state="unavailable",
    month_to_date_usd=None,
    forecast_usd=None,
    updated_at=None,
    note="loading",
)


async def cluster_view(
    factory: async_sessionmaker[AsyncSession],
    config: SwitchConfig,
    cost_cache: CostCache,
) -> ClusterView:
    """The view, made at most once a minute: the same for every admin, since
    it's the server's and not an organization's. Cost comes from its own
    cache, outside the view's lock, so a slow AWS call never holds up the
    rest of the page or anyone else's."""
    global _kept_view
    async with _view_lock:
        now = datetime.now(UTC)
        kept = _kept_view
        if kept is None or now - kept.generated_at >= CACHE_FOR:
            with no_tenant():
                async with factory() as session:
                    facts = await _facts(session, now)
            kept = _kept_view = build_view(facts, config, _COST_PENDING, now)
    reading = await cost_cache.reading(config.cluster_cost_deployment_tag)
    cost = Cost(
        state=reading.state,
        month_to_date_usd=reading.month_to_date_usd,
        forecast_usd=reading.forecast_usd,
        updated_at=reading.updated_at,
        note=reading.note,
    )
    return kept.model_copy(update={"cost": cost})


def get_cost_cache() -> CostCache:
    return process_cost_cache()


@router.get("/org/{org_id}/cluster")
async def read_cluster(
    org_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    cost_cache: Annotated[CostCache, Depends(get_cost_cache)],
) -> ClusterView:
    """The cluster dashboard. For an `org_admin` of `org_id`, which must be the
    bound workspace's organization, or the platform operator in it. Anyone
    else, an admin of another organization included, gets 403."""
    access = await organization_access(
        session, user_store, organization_store, user, operator_restores=False
    )
    # `users.role == "admin"` is the deployment operator, a global bit
    # (`authz.py`); a workspace admin is `tenant_members.role` and has no
    # standing here.
    allowed = access is not None or user.role == "admin"
    organization_id = (
        access.organization_id
        if access is not None
        else await _bound_organization(session)
    )
    if not allowed or organization_id != org_id:
        raise HTTPException(
            status_code=403, detail="Only an organization admin may do this"
        )
    # Let go of the request's connection while the view is read.
    await session.commit()
    return await cluster_view(factory, config, cost_cache)


async def _bound_organization(session: AsyncSession) -> str | None:
    tenant = await session.get(Tenant, require_tenant_id())
    return None if tenant is None else tenant.organization_id

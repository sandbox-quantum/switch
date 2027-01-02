"""Per-organization and per-workspace Apps rollout gate and operator controls.

Resolves whether Apps is enabled for a workspace (`tenant_id`) in 4 tiers:
1. Deployment feature flag `apps` (`apps_enabled(config.feature_flags)`).
   When off, Apps is disabled everywhere.
2. Explicit workspace override `tenants.apps_enabled` (`bool | None`).
3. Explicit organization override `organizations.apps_enabled` (`bool | None`).
4. Server rollout mode (`server_settings['apps_rollout_mode']`, falling back to
   `config.apps_rollout_mode`): `'enabled_by_default'` -> True, `'allowlist'` -> False.

Caches resolved state in memory with a short TTL (30s) and invalidates across
replicas via `SignalBus` (`APPS_ACCESS_CHANGED_SIGNAL`). Every operator change
records a `ServerAuditEvent`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select

from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import App, Organization, ServerSetting, Tenant
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.tenant_lookup import all_organization_ids, all_tenant_ids
from switch_core.tenant_context import no_tenant

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.signals import SignalBus

logger = logging.getLogger(__name__)

APPS_ROLLOUT_MODE_KEY = "apps_rollout_mode"
APPS_ACCESS_CHANGED_SIGNAL = "apps.access.changed"
RolloutMode = Literal["allowlist", "enabled_by_default"]
AccessSource = Literal["flag", "workspace", "organization", "server_default"]

_CACHE_TTL_SECONDS = 30.0


@dataclass(frozen=True)
class ResolvedAppsAccess:
    enabled: bool
    source: AccessSource
    rollout_mode: RolloutMode


class AppsAccessGate:
    """Process-local cached gate for per-org / per-workspace Apps rollout."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        flag_enabled: bool,
        default_rollout_mode: RolloutMode = "enabled_by_default",
        signal_bus: SignalBus | None = None,
        ttl_seconds: float = _CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._flag_enabled = flag_enabled
        self._default_rollout_mode: RolloutMode = default_rollout_mode
        self._signal_bus = signal_bus
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = asyncio.Lock()
        self._rollout_mode: RolloutMode | None = None
        self._rollout_read_at = float("-inf")
        self._tenant_cache: dict[str, tuple[ResolvedAppsAccess, float]] = {}

    def invalidate(self, tenant_id: str | None = None) -> None:
        """Drop cached state immediately (called on local mutation or signal)."""
        self._rollout_read_at = float("-inf")
        if tenant_id is None:
            self._tenant_cache.clear()
        else:
            self._tenant_cache.pop(tenant_id, None)

    async def _broadcast_change(self, payload: dict[str, Any]) -> None:
        self.invalidate()
        if self._signal_bus is not None:
            try:
                await self._signal_bus.publish(APPS_ACCESS_CHANGED_SIGNAL, payload)
            except Exception:
                logger.warning(
                    "Could not broadcast %s on signal bus",
                    APPS_ACCESS_CHANGED_SIGNAL,
                    exc_info=True,
                )

    def subscribe_signals(self) -> None:
        """Subscribe to cross-replica invalidation signals if a bus is attached."""
        if self._signal_bus is None:
            return
        self._signal_bus.subscribe(
            APPS_ACCESS_CHANGED_SIGNAL,
            lambda _payload: self.invalidate(),
        )

    async def get_rollout_mode(self) -> RolloutMode:
        now = self._clock()
        if (
            self._rollout_mode is not None
            and now - self._rollout_read_at < self._ttl
        ):
            return self._rollout_mode
        async with self._lock:
            now = self._clock()
            if (
                self._rollout_mode is not None
                and now - self._rollout_read_at < self._ttl
            ):
                return self._rollout_mode
            mode = self._default_rollout_mode
            try:
                with no_tenant():
                    async with self._session_factory() as session:
                        row = await session.get(ServerSetting, APPS_ROLLOUT_MODE_KEY)
                        if row is not None and isinstance(row.value, dict):
                            raw = row.value.get("mode")
                            if raw in ("allowlist", "enabled_by_default"):
                                mode = raw
            except Exception:
                logger.warning(
                    "Could not read apps_rollout_mode from server_settings; using default %s",
                    mode,
                    exc_info=True,
                )
            self._rollout_mode = mode
            self._rollout_read_at = self._clock()
            return mode

    async def resolve_detail(self, tenant_id: str) -> ResolvedAppsAccess:
        if not self._flag_enabled:
            return ResolvedAppsAccess(
                enabled=False,
                source="flag",
                rollout_mode=self._default_rollout_mode,
            )
        now = self._clock()
        cached = self._tenant_cache.get(tenant_id)
        if cached is not None and now - cached[1] < self._ttl:
            return cached[0]

        rollout_mode = await self.get_rollout_mode()
        tenant_override: bool | None = None
        org_override: bool | None = None
        async with tenant_session(self._session_factory, tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
            if tenant is not None:
                tenant_override = tenant.apps_enabled
                if tenant.organization_id is not None:
                    org = await session.get(Organization, tenant.organization_id)
                    if org is not None:
                        org_override = org.apps_enabled

        if tenant_override is not None:
            resolved = ResolvedAppsAccess(
                enabled=tenant_override,
                source="workspace",
                rollout_mode=rollout_mode,
            )
        elif org_override is not None:
            resolved = ResolvedAppsAccess(
                enabled=org_override,
                source="organization",
                rollout_mode=rollout_mode,
            )
        else:
            resolved = ResolvedAppsAccess(
                enabled=(rollout_mode == "enabled_by_default"),
                source="server_default",
                rollout_mode=rollout_mode,
            )
        self._tenant_cache[tenant_id] = (resolved, self._clock())
        return resolved

    async def is_enabled(self, tenant_id: str) -> bool:
        return (await self.resolve_detail(tenant_id)).enabled

    # ── Operator mutations ───────────────────────────────────────────────────

    async def set_rollout_mode(
        self,
        mode: RolloutMode,
        *,
        actor_user_id: str | None,
        reason: str = "",
    ) -> RolloutMode:
        if mode not in ("allowlist", "enabled_by_default"):
            raise ValueError(f"Unsupported rollout mode: {mode!r}")
        with no_tenant():
            async with self._session_factory() as session:
                row = await session.get(ServerSetting, APPS_ROLLOUT_MODE_KEY)
                previous = (
                    row.value.get("mode")
                    if row is not None and isinstance(row.value, dict)
                    else self._default_rollout_mode
                )
                payload = {"mode": mode, "reason": reason.strip()}
                if row is None:
                    session.add(
                        ServerSetting(key=APPS_ROLLOUT_MODE_KEY, value=payload)
                    )
                else:
                    row.value = payload
                await record_server_audit_event(
                    session,
                    actor_user_id=actor_user_id,
                    action=ServerAuditAction.APPS_ROLLOUT_MODE_CHANGED,
                    target_type="server",
                    target_id="apps",
                    details={"from": previous, "to": mode, "reason": reason.strip()},
                )
                await session.commit()
        await self._broadcast_change({"scope": "server", "mode": mode})
        return mode

    async def set_organization_enabled(
        self,
        organization_id: str,
        enabled: bool | None,
        *,
        actor_user_id: str | None,
        reason: str = "",
    ) -> bool | None:
        async with organization_session(
            self._session_factory, organization_id
        ) as session:
            org = await session.get(Organization, organization_id)
            if org is None:
                raise LookupError(f"Organization {organization_id!r} not found")
            previous = org.apps_enabled
            org.apps_enabled = enabled
            await record_server_audit_event(
                session,
                actor_user_id=actor_user_id,
                action=ServerAuditAction.APPS_ACCESS_CHANGED,
                target_type="organization",
                target_id=organization_id,
                details={
                    "from": previous,
                    "to": enabled,
                    "reason": reason.strip(),
                },
            )
            await session.commit()
        await self._broadcast_change(
            {"scope": "organization", "id": organization_id, "enabled": enabled}
        )
        return enabled

    async def set_workspace_enabled(
        self,
        tenant_id: str,
        enabled: bool | None,
        *,
        actor_user_id: str | None,
        reason: str = "",
    ) -> bool | None:
        async with tenant_session(self._session_factory, tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
            if tenant is None:
                raise LookupError(f"Workspace {tenant_id!r} not found")
            previous = tenant.apps_enabled
            tenant.apps_enabled = enabled
            await record_server_audit_event(
                session,
                actor_user_id=actor_user_id,
                action=ServerAuditAction.APPS_ACCESS_CHANGED,
                target_type="workspace",
                target_id=tenant_id,
                details={
                    "from": previous,
                    "to": enabled,
                    "reason": reason.strip(),
                },
            )
            await session.commit()
        await self._broadcast_change(
            {"scope": "workspace", "id": tenant_id, "enabled": enabled}
        )
        return enabled

    async def set_app_operator_disabled(
        self,
        tenant_id: str,
        slug: str,
        disabled: bool,
        *,
        actor_user_id: str | None,
        reason: str = "",
    ) -> bool:
        async with tenant_session(self._session_factory, tenant_id) as session:
            app = await session.scalar(
                select(App).where(App.tenant_id == tenant_id, App.slug == slug)
            )
            if app is None:
                raise LookupError(
                    f"App {slug!r} not found in workspace {tenant_id!r}"
                )
            app.disabled_by_operator = disabled
            app.disabled_reason = reason.strip() or None if disabled else None
            await record_server_audit_event(
                session,
                actor_user_id=actor_user_id,
                action=(
                    ServerAuditAction.APP_OPERATOR_DISABLED
                    if disabled
                    else ServerAuditAction.APP_OPERATOR_ENABLED
                ),
                target_type="app",
                target_id=f"{tenant_id}:{slug}",
                details={"reason": reason.strip()},
            )
            await session.commit()
        return disabled

    async def list_rollout_overview(self) -> dict[str, Any]:
        """Server-wide rollout overview of organizations and their workspaces."""
        rollout_mode = await self.get_rollout_mode()
        orgs_by_id: dict[str, dict[str, Any]] = {}
        for org_id in await all_organization_ids(self._session_factory):
            async with organization_session(self._session_factory, org_id) as session:
                org = await session.get(Organization, org_id)
                if org is None:
                    continue
                orgs_by_id[org.id] = {
                    "id": org.id,
                    "slug": org.slug,
                    "name": org.name,
                    "appsEnabled": org.apps_enabled,
                    "workspaces": [],
                }

        unassigned: list[dict[str, Any]] = []
        for tenant_id in await all_tenant_ids(self._session_factory):
            async with tenant_session(self._session_factory, tenant_id) as session:
                tenant = await session.get(Tenant, tenant_id)
                if tenant is None:
                    continue
                app_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(App)
                        .where(App.tenant_id == tenant_id)
                    )
                    or 0
                )
                resolved = await self.resolve_detail(tenant_id)
                ws_entry = {
                    "id": tenant.id,
                    "slug": tenant.slug,
                    "name": tenant.name,
                    "organizationId": tenant.organization_id,
                    "appsEnabled": tenant.apps_enabled,
                    "effectiveEnabled": resolved.enabled,
                    "effectiveSource": resolved.source,
                    "installedApps": app_count,
                }
                if (
                    tenant.organization_id is not None
                    and tenant.organization_id in orgs_by_id
                ):
                    orgs_by_id[tenant.organization_id]["workspaces"].append(ws_entry)
                else:
                    unassigned.append(ws_entry)

        orgs_list = sorted(orgs_by_id.values(), key=lambda o: o["name"].lower())
        for org in orgs_list:
            org["workspaces"].sort(key=lambda w: w["name"].lower())
        unassigned.sort(key=lambda w: w["name"].lower())
        return {
            "flagEnabled": self._flag_enabled,
            "rolloutMode": rollout_mode,
            "organizations": orgs_list,
            "unassignedWorkspaces": unassigned,
        }

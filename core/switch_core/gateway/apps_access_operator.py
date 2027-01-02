"""Operator routes for per-organization and per-workspace Apps rollout control.

Mounted under `/shared-cloud/apps-access` and gated exclusively by
`require_operator` (Switch platform operators only). Every mutation is
recorded in `server_audit_events` and invalidates cached rollout state
across replicas via `SignalBus`.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from switch_core.apps.access import AppsAccessGate, RolloutMode
from switch_core.db.models import User
from switch_core.visibility.guards import require_operator

router = APIRouter(prefix="/shared-cloud/apps-access", tags=["apps-operator"])


def get_apps_access(request: Request) -> AppsAccessGate:
    gate = getattr(request.app.state, "apps_access", None)
    if not isinstance(gate, AppsAccessGate):
        raise HTTPException(
            status_code=503, detail="Apps access gate is not configured on this server."
        )
    return gate


AppsAccess = Annotated[AppsAccessGate, Depends(get_apps_access)]
Operator = Annotated[User, Depends(require_operator)]


class RolloutModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["allowlist", "enabled_by_default"]
    reason: str = Field(default="", max_length=500)


class AccessToggleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # True = explicitly enabled, False = explicitly disabled, None = inherit
    enabled: bool | None
    reason: str = Field(default="", max_length=500)


class AppOperatorDisableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disabled: bool
    reason: str = Field(default="", max_length=500)


@router.get("")
async def list_apps_rollout(
    _operator: Operator,
    gate: AppsAccess,
) -> dict[str, Any]:
    """Server-wide Apps rollout mode, organizations, and workspaces."""
    return await gate.list_rollout_overview()


@router.put("/rollout-mode")
async def set_apps_rollout_mode(
    body: RolloutModeBody,
    operator: Operator,
    gate: AppsAccess,
) -> dict[str, Any]:
    """Switch the server default rollout mode (`allowlist` or `enabled_by_default`)."""
    mode: RolloutMode = await gate.set_rollout_mode(
        body.mode, actor_user_id=operator.id, reason=body.reason
    )
    return {"rolloutMode": mode}


@router.put("/organizations/{organization_id}")
async def set_organization_apps_access(
    organization_id: str,
    body: AccessToggleBody,
    operator: Operator,
    gate: AppsAccess,
) -> dict[str, Any]:
    """Enable, disable, or inherit Apps for an organization."""
    try:
        enabled = await gate.set_organization_enabled(
            organization_id,
            body.enabled,
            actor_user_id=operator.id,
            reason=body.reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"organizationId": organization_id, "appsEnabled": enabled}


@router.put("/workspaces/{tenant_id}")
async def set_workspace_apps_access(
    tenant_id: str,
    body: AccessToggleBody,
    operator: Operator,
    gate: AppsAccess,
) -> dict[str, Any]:
    """Enable, disable, or inherit Apps for a single workspace."""
    try:
        enabled = await gate.set_workspace_enabled(
            tenant_id,
            body.enabled,
            actor_user_id=operator.id,
            reason=body.reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"workspaceId": tenant_id, "appsEnabled": enabled}


@router.put("/workspaces/{tenant_id}/apps/{slug}/disable")
async def set_app_operator_disabled(
    tenant_id: str,
    slug: str,
    body: AppOperatorDisableBody,
    operator: Operator,
    gate: AppsAccess,
) -> dict[str, Any]:
    """Emergency operator kill-switch for a single app in a workspace."""
    try:
        disabled = await gate.set_app_operator_disabled(
            tenant_id,
            slug,
            body.disabled,
            actor_user_id=operator.id,
            reason=body.reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"workspaceId": tenant_id, "slug": slug, "disabledByOperator": disabled}

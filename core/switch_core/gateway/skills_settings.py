"""Dedicated organization and workspace settings routes for skill GitHub imports.

GitHub skill imports require all three gates to be on:
1. The server feature flag ``skills_github_import`` (off unless listed in
   ``FEATURE_FLAGS_ENABLED``).
2. The organization setting ``organizations.skills_github_import_enabled``
   (default on; org-admin-only write; turning it off never overwrites
   individual workspaces' stored values).
3. The workspace setting ``tenants.skills_github_import_enabled`` (default on;
   workspace-admin-only write; locked off while the org setting is off).

Zip and folder uploads are always on and never pass through these gates.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.config import SwitchConfig
from switch_core.db.audit import (
    AuditAction,
    OrganizationAuditAction,
    record_audit_event,
    record_organization_audit_event,
)
from switch_core.db.models import Organization, Tenant, User, require_tenant_id
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.user_store import UserStore
from switch_core.feature_flags import SKILLS_GITHUB_IMPORT
from switch_core.gateway.auth import get_current_user, require_tenant_admin
from switch_core.gateway.dependencies import (
    get_config,
    get_organization_store,
    get_session,
    get_user_store,
)
from switch_core.gateway.organizations import require_organization_admin

router = APIRouter()


@dataclass(frozen=True, slots=True)
class GitHubImportGate:
    server_flag_enabled: bool
    org_enabled: bool
    workspace_enabled: bool
    organization_name: str | None = None

    @property
    def enabled(self) -> bool:
        return self.server_flag_enabled and self.org_enabled and self.workspace_enabled

    @property
    def disabled_by(self) -> Literal["server_flag", "organization", "workspace"] | None:
        if not self.server_flag_enabled:
            return "server_flag"
        if not self.org_enabled:
            return "organization"
        if not self.workspace_enabled:
            return "workspace"
        return None


class WorkspaceSkillsSettingsResponse(BaseModel):
    github_import_enabled: bool
    workspace_github_import_enabled: bool
    org_github_import_enabled: bool
    server_flag_enabled: bool
    disabled_by: Literal["server_flag", "organization", "workspace"] | None = None
    organization_name: str | None = None


class OrganizationSkillsSettingsResponse(BaseModel):
    github_import_enabled: bool
    server_flag_enabled: bool


class SkillsGitHubImportUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    github_import_enabled: bool


async def get_github_import_gate(
    session: AsyncSession, config: SwitchConfig
) -> GitHubImportGate:
    """Evaluate all three GitHub import gates for the current tenant."""
    tenant_id = require_tenant_id()
    server_flag = bool(config.feature_flags.get(SKILLS_GITHUB_IMPORT, False))
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    workspace_enabled = bool(tenant.skills_github_import_enabled)
    # Standalone workspaces have no parent organization, so only the server flag
    # and workspace toggle apply. If `organization_id` is set to a row that is
    # missing (e.g., deleted/unlinked), there is no org policy to block import.
    org_enabled = True
    organization_name: str | None = None
    if tenant.organization_id is not None:
        org = (
            await session.execute(
                select(Organization).where(Organization.id == tenant.organization_id)
            )
        ).scalar_one_or_none()
        if org is not None:
            org_enabled = bool(org.skills_github_import_enabled)
            organization_name = org.name
    return GitHubImportGate(
        server_flag_enabled=server_flag,
        org_enabled=org_enabled,
        workspace_enabled=workspace_enabled,
        organization_name=organization_name,
    )


async def require_github_import_enabled(
    session: AsyncSession, config: SwitchConfig
) -> None:
    """Enforce all three GitHub import gates on every GitHub import/re-import request."""
    gate = await get_github_import_gate(session, config)
    if gate.enabled:
        return
    if gate.disabled_by == "server_flag":
        msg = (
            "Importing skills from GitHub isn't available on this server yet."
            if config.deployment_kind == "managed_by_console"
            else "Importing skills from GitHub is not enabled on this server."
        )
        raise HTTPException(
            status_code=403,
            detail={
                "code": "github_import_disabled",
                "disabled_by": "server_flag",
                "message": msg,
            },
        )
    if gate.disabled_by == "organization":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "github_import_disabled",
                "disabled_by": "organization",
                "message": "Importing skills from GitHub has been disabled by your organization administrator.",
            },
        )
    raise HTTPException(
        status_code=403,
        detail={
            "code": "github_import_disabled",
            "disabled_by": "workspace",
            "message": "Importing skills from GitHub has been disabled by your workspace administrator.",
        },
    )


@router.get(
    "/workspace/skills-settings", response_model=WorkspaceSkillsSettingsResponse
)
async def get_workspace_skills_settings(
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> WorkspaceSkillsSettingsResponse:
    gate = await get_github_import_gate(session, config)
    return WorkspaceSkillsSettingsResponse(
        github_import_enabled=gate.enabled,
        workspace_github_import_enabled=gate.workspace_enabled,
        org_github_import_enabled=gate.org_enabled,
        server_flag_enabled=gate.server_flag_enabled,
        disabled_by=gate.disabled_by,
        organization_name=gate.organization_name,
    )


@router.patch(
    "/workspace/skills-settings", response_model=WorkspaceSkillsSettingsResponse
)
async def update_workspace_skills_settings(
    body: SkillsGitHubImportUpdateRequest,
    admin: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> WorkspaceSkillsSettingsResponse:
    tenant_id = require_tenant_id()
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    org_enabled = True
    if tenant.organization_id is not None:
        org = (
            await session.execute(
                select(Organization).where(Organization.id == tenant.organization_id)
            )
        ).scalar_one_or_none()
        if org is not None:
            org_enabled = bool(org.skills_github_import_enabled)

    if body.github_import_enabled and not org_enabled:
        raise HTTPException(
            status_code=403,
            detail="GitHub skill imports are disabled by your organization administrator and cannot be enabled at the workspace level.",
        )

    previous = bool(tenant.skills_github_import_enabled)
    tenant.skills_github_import_enabled = body.github_import_enabled
    await record_audit_event(
        session,
        tenant_id=tenant_id,
        actor_user_id=admin.id,
        action=(
            AuditAction.WORKSPACE_SKILLS_GITHUB_IMPORT_ENABLED
            if body.github_import_enabled
            else AuditAction.WORKSPACE_SKILLS_GITHUB_IMPORT_DISABLED
        ),
        target_type="tenant",
        target_id=tenant_id,
        details={
            "previous": previous,
            "github_import_enabled": body.github_import_enabled,
        },
    )
    await session.commit()

    gate = await get_github_import_gate(session, config)
    return WorkspaceSkillsSettingsResponse(
        github_import_enabled=gate.enabled,
        workspace_github_import_enabled=gate.workspace_enabled,
        org_github_import_enabled=gate.org_enabled,
        server_flag_enabled=gate.server_flag_enabled,
        disabled_by=gate.disabled_by,
        organization_name=gate.organization_name,
    )


@router.get(
    "/organizations/current/skills-settings",
    response_model=OrganizationSkillsSettingsResponse,
)
async def get_organization_skills_settings(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> OrganizationSkillsSettingsResponse:
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    org = (
        await session.execute(
            select(Organization).where(Organization.id == access.organization_id)
        )
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return OrganizationSkillsSettingsResponse(
        github_import_enabled=bool(org.skills_github_import_enabled),
        server_flag_enabled=bool(config.feature_flags.get(SKILLS_GITHUB_IMPORT, False)),
    )


@router.patch(
    "/organizations/current/skills-settings",
    response_model=OrganizationSkillsSettingsResponse,
)
async def update_organization_skills_settings(
    body: SkillsGitHubImportUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> OrganizationSkillsSettingsResponse:
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    org = (
        await session.execute(
            select(Organization).where(Organization.id == access.organization_id)
        )
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")

    previous = bool(org.skills_github_import_enabled)
    # Turning the org setting off never overwrites individual workspaces' stored
    # `skills_github_import_enabled` values; turning it back on restores them.
    org.skills_github_import_enabled = body.github_import_enabled
    await record_organization_audit_event(
        session,
        organization_id=org.id,
        actor_user_id=user.id,
        action=(
            OrganizationAuditAction.SKILLS_GITHUB_IMPORT_ENABLED
            if body.github_import_enabled
            else OrganizationAuditAction.SKILLS_GITHUB_IMPORT_DISABLED
        ),
        target_type="organization",
        target_id=org.id,
        details={
            "previous": previous,
            "github_import_enabled": body.github_import_enabled,
        },
    )
    await session.commit()

    return OrganizationSkillsSettingsResponse(
        github_import_enabled=bool(org.skills_github_import_enabled),
        server_flag_enabled=bool(config.feature_flags.get(SKILLS_GITHUB_IMPORT, False)),
    )

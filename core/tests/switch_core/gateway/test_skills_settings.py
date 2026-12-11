"""Tests for the skills_github_import feature flag and dedicated org/workspace settings routes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import AuditAction, OrganizationAuditAction
from switch_core.db.models import (
    AuditEvent,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    Tenant,
    require_tenant_id,
)
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.user_store import UserStore
from switch_core.feature_flags import KNOWN_FEATURE_FLAGS, SKILLS_GITHUB_IMPORT
from switch_core.gateway.skills_settings import (
    SkillsGitHubImportUpdateRequest,
    get_organization_skills_settings,
    get_workspace_skills_settings,
    require_github_import_enabled,
    update_organization_skills_settings,
    update_workspace_skills_settings,
)
from tests.switch_core.gateway.agent_route_harness import add_user

_USER_STORE = UserStore()
_ORG_STORE = OrganizationStore()


def _cfg(*, github_flag: bool) -> Any:
    return SimpleNamespace(feature_flags={SKILLS_GITHUB_IMPORT: github_flag})


async def _ensure_org(session: AsyncSession, admin_user_id: str) -> Organization:
    tenant_id = require_tenant_id()
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one()
    if tenant.organization_id is not None:
        org = (
            await session.execute(
                select(Organization).where(Organization.id == tenant.organization_id)
            )
        ).scalar_one()
    else:
        org = Organization(slug=f"org-{tenant_id[:8]}", name="Test Org")
        session.add(org)
        await session.flush()
        tenant.organization_id = org.id
        await session.flush()

    existing_member = (
        await session.execute(
            select(OrganizationMember).where(
                OrganizationMember.organization_id == org.id,
                OrganizationMember.user_id == admin_user_id,
            )
        )
    ).scalar_one_or_none()
    if existing_member is None:
        session.add(
            OrganizationMember(
                organization_id=org.id,
                user_id=admin_user_id,
                role="org_admin",
            )
        )
        await session.flush()
    return org


def test_skills_github_import_flag_is_registered_opt_in() -> None:
    assert SKILLS_GITHUB_IMPORT in KNOWN_FEATURE_FLAGS


@pytest.mark.asyncio
async def test_three_gate_evaluation_and_org_override_preserves_workspace_value(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        admin = await add_user(session, name="org-admin", role="admin")
        org = await _ensure_org(session, admin.id)
        await session.commit()

        # 1. Server flag off -> blocked even though org & workspace default true.
        off_cfg = _cfg(github_flag=False)
        ws = await get_workspace_skills_settings(admin, session, off_cfg)
        assert ws.github_import_enabled is False
        assert ws.server_flag_enabled is False
        assert ws.workspace_github_import_enabled is True
        assert ws.org_github_import_enabled is True
        assert ws.disabled_by == "server_flag"
        with pytest.raises(HTTPException) as exc:
            await require_github_import_enabled(session, off_cfg)
        assert exc.value.status_code == 403

        # 2. Server flag on -> all three gates on.
        on_cfg = _cfg(github_flag=True)
        await require_github_import_enabled(session, on_cfg)
        ws_on = await get_workspace_skills_settings(admin, session, on_cfg)
        assert ws_on.github_import_enabled is True
        assert ws_on.disabled_by is None

        # 3. Workspace admin turns workspace off -> blocked + workspace audit row written.
        ws_off = await update_workspace_skills_settings(
            SkillsGitHubImportUpdateRequest(github_import_enabled=False),
            admin,
            session,
            on_cfg,
        )
        assert ws_off.github_import_enabled is False
        assert ws_off.workspace_github_import_enabled is False
        assert ws_off.disabled_by == "workspace"
        with pytest.raises(HTTPException) as exc_ws:
            await require_github_import_enabled(session, on_cfg)
        assert exc_ws.value.status_code == 403

        # Turn workspace back on.
        ws_restored = await update_workspace_skills_settings(
            SkillsGitHubImportUpdateRequest(github_import_enabled=True),
            admin,
            session,
            on_cfg,
        )
        assert ws_restored.github_import_enabled is True

        # 4. Org admin turns org off -> blocks workspace WITHOUT overwriting workspace value.
        org_off = await update_organization_skills_settings(
            SkillsGitHubImportUpdateRequest(github_import_enabled=False),
            admin,
            session,
            _USER_STORE,
            _ORG_STORE,
            on_cfg,
        )
        assert org_off.github_import_enabled is False

        ws_under_org_off = await get_workspace_skills_settings(admin, session, on_cfg)
        assert ws_under_org_off.github_import_enabled is False
        assert ws_under_org_off.org_github_import_enabled is False
        assert ws_under_org_off.workspace_github_import_enabled is True  # preserved!
        assert ws_under_org_off.disabled_by == "organization"

        # Workspace admin cannot turn GitHub import back on while org is off.
        with pytest.raises(HTTPException) as exc_locked:
            await update_workspace_skills_settings(
                SkillsGitHubImportUpdateRequest(github_import_enabled=True),
                admin,
                session,
                on_cfg,
            )
        assert exc_locked.value.status_code == 403

        # Turning org back on restores effective workspace value without touching workspace row.
        org_on = await update_organization_skills_settings(
            SkillsGitHubImportUpdateRequest(github_import_enabled=True),
            admin,
            session,
            _USER_STORE,
            _ORG_STORE,
            on_cfg,
        )
        assert org_on.github_import_enabled is True
        org_read = await get_organization_skills_settings(
            admin, session, _USER_STORE, _ORG_STORE, on_cfg
        )
        assert org_read.github_import_enabled is True

        ws_final = await get_workspace_skills_settings(admin, session, on_cfg)
        assert ws_final.github_import_enabled is True
        assert ws_final.workspace_github_import_enabled is True

        # Verify workspace & org audit events were written.
        ws_audits = (
            (
                await session.execute(
                    select(AuditEvent.action).where(
                        AuditEvent.tenant_id == require_tenant_id(),
                        AuditEvent.action.in_(
                            [
                                AuditAction.WORKSPACE_SKILLS_GITHUB_IMPORT_DISABLED,
                                AuditAction.WORKSPACE_SKILLS_GITHUB_IMPORT_ENABLED,
                            ]
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert set(ws_audits) == {
            AuditAction.WORKSPACE_SKILLS_GITHUB_IMPORT_DISABLED,
            AuditAction.WORKSPACE_SKILLS_GITHUB_IMPORT_ENABLED,
        }

        org_audits = (
            (
                await session.execute(
                    select(OrganizationAuditEvent.action).where(
                        OrganizationAuditEvent.organization_id == org.id,
                        OrganizationAuditEvent.action.in_(
                            [
                                OrganizationAuditAction.SKILLS_GITHUB_IMPORT_DISABLED,
                                OrganizationAuditAction.SKILLS_GITHUB_IMPORT_ENABLED,
                            ]
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert set(org_audits) == {
            OrganizationAuditAction.SKILLS_GITHUB_IMPORT_DISABLED,
            OrganizationAuditAction.SKILLS_GITHUB_IMPORT_ENABLED,
        }

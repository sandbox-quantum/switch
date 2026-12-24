"""The organization's people across its workspaces, against Postgres.

Its admins see which of its workspaces each person is in, and their role in
each, and add someone already in the organization to another of them. Only
an org admin adds; someone outside the organization is invited instead.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.service_account import SERVICE_ACCOUNT_ADMIN_REFUSAL
from switch_core.bridges.agent.registration_bootstrap import (
    BOOTSTRAP_OWNER_MARKER_META_KEY,
)
from switch_core.db.audit import AuditAction, OrganizationAuditAction
from switch_core.db.models import (
    AuditEvent,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.gateway import organization_workspaces
from switch_core.gateway.organizations import OrganizationAccess
from switch_core.gateway.schemas import OrganizationMemberAddRequest
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.test_organization_routes import _app, _client
from tests.switch_core.gateway.test_workspace_archive_routes import (
    WORKSPACES,
    _organization,
    _with_archive,
)
from tests.telemetry_records import recording_telemetry

pytestmark = pytest.mark.asyncio

MEMBERS = "/organizations/current/members"


def _workspaces(listed: list[dict], user_id: str) -> list[tuple[str, str, bool]]:
    [row] = [row for row in listed if row["user_id"] == user_id]
    return [(w["id"], w["role"], w["archived"]) for w in row["workspaces"]]


async def test_each_person_comes_with_the_workspaces_they_are_in(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    app = _app(session_factory, one_organization_one_workspace=False)
    _with_archive(app)
    org = await _organization(session_factory, app)
    async with _client(app, org.ada, org.first) as client:
        before = await client.get(MEMBERS)
        await client.post(f"{WORKSPACES}/{org.second}/archive")
        after = await client.get(MEMBERS)

    assert before.status_code == 200, before.text
    listed = before.json()
    # She made the second, which made her its admin too; in name order.
    assert _workspaces(listed, org.ada) == [
        (org.first, "admin", False),
        (org.second, "admin", False),
    ]
    assert _workspaces(listed, org.bob) == [(org.second, "member", False)]
    assert _workspaces(listed, org.carol) == [(org.second, "admin", False)]
    assert _workspaces(after.json(), org.bob) == [(org.second, "member", True)]


async def test_an_org_admin_adds_someone_in_the_organization_to_another_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(session_factory, one_organization_one_workspace=False)
    _with_archive(app)
    org = await _organization(session_factory, app)
    service, sink = recording_telemetry()
    monkeypatch.setattr(organization_workspaces, "current_telemetry", lambda: service)

    async with _client(app, org.ada, org.first) as client:
        added = await client.post(
            f"{WORKSPACES}/{org.first}/members",
            json={"user_id": org.bob, "role": "member"},
        )
        again = await client.post(
            f"{WORKSPACES}/{org.first}/members",
            json={"user_id": org.bob, "role": "admin"},
        )
        listed = await client.get(MEMBERS)

    assert added.status_code == 201, added.text
    assert added.json() == {
        "id": org.first,
        "name": "Acme",
        "role": "member",
        "archived": False,
        "remove_blocked_reason": None,
    }
    assert again.status_code == 409
    # Bob's join, though Ada's request: it is Bob in the workspace.
    assert sink.events("workspace_member_joined") == [
        {"via": "admin_added", "role": "member"}
    ]
    assert sink.sent[0].identity["user_id"] == (
        service.person_ids(org.bob).user_id  # type: ignore[union-attr]
    )
    assert set(_workspaces(listed.json(), org.bob)) == {
        (org.first, "member", False),
        (org.second, "member", False),
    }
    async with tenant_session(session_factory, org.first) as session:
        [workspace_event] = list(
            await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.action == AuditAction.MEMBER_ADDED_BY_ORGANIZATION
                )
            )
        )
        [organization_event] = list(
            await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.action
                    == OrganizationAuditAction.MEMBER_ADDED_TO_WORKSPACE
                )
            )
        )
    assert (workspace_event.target_id, workspace_event.details) == (
        org.bob,
        {"role": "member"},
    )
    assert organization_event.details == {
        "workspace": org.first,
        "workspace_name": "Acme",
        "role": "member",
        "workspace_id": org.first,
    }


async def test_adding_organization_member_validates_role_and_refuses_service_account_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = User(id="ada", name="Ada", email="ada@example.invalid", role="user")
    organization = Organization(id="org-1", slug="acme", name="Acme")
    with tenant_scope("ws-0"):
        acting = organization_workspaces.Acting(
            OrganizationAccess(organization_id="org-1", platform_access=False),
            organization,
            actor,
        )
    tenant = Tenant(
        id="ws-1",
        slug="acme",
        name="Acme",
        organization_id="org-1",
        archived_at=None,
    )
    bound = AsyncMock(spec=AsyncSession)
    bound.get.return_value = OrganizationMember(
        organization_id="org-1", user_id="robot", role="member"
    )

    @asynccontextmanager
    async def fake_in_workspace(
        *_args: object, **_kwargs: object
    ) -> AsyncIterator[tuple[AsyncSession, Tenant]]:
        yield bound, tenant

    monkeypatch.setattr(
        organization_workspaces, "acting_org_admin", AsyncMock(return_value=acting)
    )
    monkeypatch.setattr(organization_workspaces, "refuse_if_linked", lambda *_: None)
    monkeypatch.setattr(
        organization_workspaces, "in_organization_workspace", fake_in_workspace
    )
    monkeypatch.setattr(
        organization_workspaces, "report_workspace_join", lambda *_a, **_kw: None
    )
    record_ws_audit = AsyncMock()
    record_org_audit = AsyncMock()
    monkeypatch.setattr(organization_workspaces, "record_audit_event", record_ws_audit)
    monkeypatch.setattr(
        organization_workspaces,
        "record_organization_audit_event",
        record_org_audit,
    )

    user_store = AsyncMock()
    user_store.tenant_role.return_value = None
    robot = User(
        id="robot",
        name="Robot",
        email="robot@example.invalid",
        role="user",
        metadata_={BOOTSTRAP_OWNER_MARKER_META_KEY: True},
    )
    user_store.get.return_value = robot

    with pytest.raises(HTTPException) as invalid:
        await organization_workspaces.add_organization_member_to_workspace(
            workspace_id="ws-1",
            req=OrganizationMemberAddRequest.model_construct(
                user_id="robot",
                role="superadmin",  # type: ignore[arg-type]
            ),
            session=bound,
            session_factory=AsyncMock(),
            user_store=user_store,
            organization_store=AsyncMock(),
            organization_directory=AsyncMock(),
            user=actor,
        )
    assert invalid.value.status_code == 400
    assert invalid.value.detail == "Invalid role: superadmin"
    user_store.add_membership.assert_not_awaited()

    with pytest.raises(HTTPException) as refused:
        await organization_workspaces.add_organization_member_to_workspace(
            workspace_id="ws-1",
            req=OrganizationMemberAddRequest.model_construct(
                user_id="robot",
                role="owner",  # type: ignore[arg-type]
            ),
            session=bound,
            session_factory=AsyncMock(),
            user_store=user_store,
            organization_store=AsyncMock(),
            organization_directory=AsyncMock(),
            user=actor,
        )
    assert refused.value.status_code == 409
    assert refused.value.detail == SERVICE_ACCOUNT_ADMIN_REFUSAL
    user_store.add_membership.assert_not_awaited()

    bob = User(id="bob", name="Bob", email="bob@example.invalid", role="user")
    user_store.get.return_value = bob
    added = await organization_workspaces.add_organization_member_to_workspace(
        workspace_id="ws-1",
        req=OrganizationMemberAddRequest.model_construct(
            user_id="bob",
            role="owner",  # type: ignore[arg-type]
        ),
        session=bound,
        session_factory=AsyncMock(),
        user_store=user_store,
        organization_store=AsyncMock(),
        organization_directory=AsyncMock(),
        user=actor,
    )
    assert added.role == "admin"
    user_store.add_membership.assert_awaited_once_with(
        bound,
        tenant_id="ws-1",
        user_id="bob",
        role="admin",
        organization_role="member",
    )
    assert record_ws_audit.await_args is not None
    assert record_ws_audit.await_args.kwargs["details"] == {"role": "admin"}
    assert record_org_audit.await_args is not None
    assert record_org_audit.await_args.kwargs["details"]["role"] == "admin"

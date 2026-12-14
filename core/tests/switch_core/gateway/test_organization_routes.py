"""`/organizations/current/members`: an organization's `org_admin`s list its
members, grant or take back `org_admin` and remove members, never below one
`org_admin`. Also the workspace roster's organization admins, and the
platform operator's access, which every workspace it enters records."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.service_account import (
    SERVICE_ACCOUNT_ADMIN_REFUSAL,
    SERVICE_ACCOUNT_REMOVAL_REFUSAL,
)
from switch_core.bridges.agent.registration_bootstrap import (
    BOOTSTRAP_OWNER_MARKER_META_KEY,
)
from switch_core.config import SwitchConfig
from switch_core.connections.broker import ServiceBroker
from switch_core.connections.loader import CATALOG
from switch_core.connections.sign_in_flows import SignInFlows
from switch_core.db.audit import AuditAction, OrganizationAuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    AuditEvent,
    Client,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    Room,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.tenant_store import TenantStore
from switch_core.db.stores.user_store import UserStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import organizations, workspace_creation
from switch_core.gateway.auth import (
    SECOND_ORGANIZATION_REFUSAL,
    SECOND_WORKSPACE_REFUSAL,
    create_jwt,
    decode_jwt,
    describe_session_state,
)
from switch_core.gateway.identity_sessions import IdentitySessions
from switch_core.gateway.invite_mail import InviteMailer
from switch_core.gateway.organization_workspaces import (
    router as organization_workspaces_router,
)
from switch_core.gateway.organizations import LAST_ORGANIZATION_ADMIN_REFUSAL
from switch_core.gateway.organizations import router as organizations_router
from switch_core.gateway.schemas import TenantMembershipResponse
from switch_core.gateway.tenants import router as tenants_router
from switch_core.keys import Keyring
from switch_core.organization_admin_notices import OrganizationAdminNotices
from switch_core.organization_directory import LocalDirectory
from tests.telemetry_records import recording_telemetry

# Where the organization admins' e-mails link to.
DASHBOARD = "https://dashboard.example.invalid"

_KEYRING = Keyring.parse(
    "test:" + "organization-routes-test-secret-" + "0" * 32, legacy_secret=None
)


class _FakeClientLifecycle:
    """`ClientLifecycleService.create_tenant`'s database half, without the
    admin client it provisions."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_tenant(self, name: str, slug: str, organization_id: str) -> Tenant:
        tenant = Tenant(
            id=str(uuid.uuid4()),
            name=name,
            slug=slug,
            organization_id=organization_id,
        )
        async with tenant_session(self._session_factory, tenant.id) as session:
            await TenantStore().create(session, tenant)
            await session.commit()
        return tenant


def _app(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    signup_mode: str = "open",
    max_workspaces_per_user: int = 3,
    one_organization_one_workspace: bool = True,
    mailer: InviteMailer | None = None,
) -> FastAPI:
    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(organizations_router)
    app.include_router(organization_workspaces_router)
    app.include_router(tenants_router)
    app.dependency_overrides[gw_deps.get_session] = _session_dep
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: (
        LocalDirectory()
    )
    app.dependency_overrides[gw_deps.get_organization_store] = lambda: (
        OrganizationStore()
    )
    app.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: (
        _FakeClientLifecycle(session_factory)
    )
    app.dependency_overrides[gw_deps.get_agent_store] = lambda: AgentStore()
    app.dependency_overrides[gw_deps.get_room_store] = lambda: RoomStore()
    app.dependency_overrides[gw_deps.get_api_key_store] = lambda: ApiKeyStore()
    app.dependency_overrides[gw_deps.get_organization_admin_notices] = lambda: (
        OrganizationAdminNotices(session_factory, mailer, DASHBOARD)
    )
    app.dependency_overrides[gw_deps.get_protocol] = lambda: SimpleNamespace(
        api_key_cache=SimpleNamespace(invalidate=lambda key_hash: None)
    )
    app.state.sign_in_flows = SignInFlows(session_factory, _KEYRING)
    app.state.identity_sessions = IdentitySessions(session_factory, None, _KEYRING)
    app.state.service_broker = ServiceBroker(
        session_factory=session_factory,
        keyring=_KEYRING,
        catalog=CATALOG,
        adapters={},
        organization_apps=None,
        disabled={},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING,
        gateway_cookie_secure=False,
        gateway_tenant_choice_enabled=False,
        gateway_signup_mode=signup_mode,
        gateway_max_workspaces_per_user=max_workspaces_per_user,
        organizations_created_in_directory=False,
        trust_app_url="https://app.switchagents.ai",
        one_organization_one_workspace=one_organization_one_workspace,
        hosted_agents_enabled=False,
        deployment_kind="switch_cloud",
    )
    app.state.hosted_controller_settings = None
    return app


def _client(app: FastAPI, user_id: str, tenant_id: str | None) -> httpx.AsyncClient:
    token = create_jwt(
        user_id,
        f"{user_id}@example.invalid",
        "user",
        _KEYRING,
        tenant_id,
        session_version=0,
        auth_time=datetime.now(UTC),
        session_id=secrets.token_urlsafe(16),
        identity_session=None,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={"switch_auth": token},
    )


async def _workspace(
    session_factory: async_sessionmaker[AsyncSession],
    members: dict[str, tuple[str, str]],
) -> str:
    """A workspace in an organization of its own, with `members`
    (name -> (workspace role, organization role)). Users are named by id."""
    organization_id = f"org-{uuid.uuid4().hex[:8]}"
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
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
            session.add(
                OrganizationMember(
                    organization_id=organization_id,
                    user_id=name,
                    role=organization_role,
                )
            )
        await session.commit()
    return tenant_id


async def _in_the_default_workspace(
    session_factory: async_sessionmaker[AsyncSession],
    members: dict[str, tuple[str, str]],
) -> str:
    """`members` (name -> (workspace role, organization role)) added to the
    default workspace and the organization it belongs to, which the test
    database seeds. Users are named by id."""
    async with session_factory() as session:
        for name, (workspace_role, organization_role) in members.items():
            session.add(
                User(id=name, name=name, email=f"{name}@example.invalid", role="user")
            )
            await session.flush()
            session.add(
                TenantMember(
                    tenant_id=TENANT_ZERO_ID, user_id=name, role=workspace_role
                )
            )
            session.add(
                OrganizationMember(
                    organization_id=TENANT_ZERO_ID,
                    user_id=name,
                    role=organization_role,
                )
            )
        await session.commit()
    return TENANT_ZERO_ID


def _name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


class TestListing:
    async def test_an_org_admin_sees_every_member_and_their_role(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.get("/organizations/current/members")

        assert response.status_code == 200, response.text
        assert {row["user_id"]: row["role"] for row in response.json()} == {
            ada: "org_admin",
            bob: "member",
        }

    async def test_the_service_account_says_why_it_stays_in_the_default_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Both ways the page offers to remove it, from the organization and
        from a workspace, say why instead of failing when tried, and the
        route refuses it in the same words."""
        ada, robot = _name("ada"), _name("robot")
        tenant_id = await _in_the_default_workspace(
            session_factory, {ada: ("admin", "org_admin"), robot: ("member", "member")}
        )
        async with session_factory() as session:
            account = await session.get(User, robot)
            assert account is not None
            account.metadata_ = {BOOTSTRAP_OWNER_MARKER_META_KEY: True}
            await session.commit()

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.get("/organizations/current/members")
            removed = await client.delete(f"/organizations/current/members/{robot}")

        assert (removed.status_code, removed.json()["detail"]) == (
            409,
            SERVICE_ACCOUNT_REMOVAL_REFUSAL,
        )
        assert response.status_code == 200, response.text
        rows = {row["user_id"]: row for row in response.json()}
        assert (rows[robot]["can_remove"], rows[robot]["remove_blocked_reason"]) == (
            False,
            SERVICE_ACCOUNT_REMOVAL_REFUSAL,
        )
        assert [w["remove_blocked_reason"] for w in rows[robot]["workspaces"]] == [
            SERVICE_ACCOUNT_REMOVAL_REFUSAL
        ]
        assert [w["remove_blocked_reason"] for w in rows[ada]["workspaces"]] == [None]

    async def test_a_workspace_admin_who_is_no_org_admin_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "member")}
        )

        async with _client(_app(session_factory), bob, tenant_id) as client:
            response = await client.get("/organizations/current/members")

        assert response.status_code == 403


class TestChangingRoles:
    async def test_an_org_admin_grants_org_admin_and_it_is_audited(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )

        assert response.status_code == 200, response.text
        assert response.json()["role"] == "org_admin"
        [event] = await _organization_events(
            session_factory, tenant_id, OrganizationAuditAction.ROLE_CHANGED
        )
        assert event.actor_user_id == ada and event.target_id == bob
        assert event.details == {
            "from": "member",
            "to": "org_admin",
            "workspace_id": tenant_id,
        }

    async def test_the_service_account_cannot_be_made_org_admin(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """An org admin administers every workspace of the organization, and
        agents added with the shared registration token act with their
        owner's role: the row says it can't be granted, and the route refuses
        when asked anyway."""
        ada, bob, robot = _name("ada"), _name("bob"), _name("robot")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "org_admin"),
                bob: ("member", "member"),
                robot: ("member", "member"),
            },
        )
        async with session_factory() as session:
            account = await session.get(User, robot)
            assert account is not None
            account.metadata_ = {BOOTSTRAP_OWNER_MARKER_META_KEY: True}
            await session.commit()

        async with _client(_app(session_factory), ada, tenant_id) as client:
            listed = await client.get("/organizations/current/members")
            promoted = await client.patch(
                f"/organizations/current/members/{robot}", json={"role": "org_admin"}
            )

        grants = {row["user_id"]: row["can_grant_org_admin"] for row in listed.json()}
        assert grants[robot] is False and grants[bob] is True
        services = {row["user_id"]: row["service_account"] for row in listed.json()}
        assert services[robot] is True and services[bob] is False
        assert promoted.status_code == 409, promoted.text
        assert promoted.json()["detail"] == SERVICE_ACCOUNT_ADMIN_REFUSAL
        async with session_factory() as session:
            member = await session.scalar(
                select(OrganizationMember).where(OrganizationMember.user_id == robot)
            )
            assert member is not None and member.role == "member"

    async def test_a_member_cannot_grant_themselves_org_admin(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "member")}
        )

        async with _client(_app(session_factory), bob, tenant_id) as client:
            response = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )

        assert response.status_code == 403

    @pytest.mark.parametrize("another_admin", [True, False])
    async def test_an_org_admin_steps_down_while_another_remains(
        self, session_factory: async_sessionmaker[AsyncSession], another_admin: bool
    ) -> None:
        """Their own role is theirs to change; the last one of all stays, as
        nobody else could grant the role again."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "org_admin"),
                bob: ("member", "org_admin" if another_admin else "member"),
            },
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.patch(
                f"/organizations/current/members/{ada}", json={"role": "member"}
            )

        assert response.status_code == (200 if another_admin else 409), response.text
        if another_admin:
            assert response.json()["role"] == "member"
            # Still in the workspace by her own membership, so still bound to it.
            assert "set-cookie" not in response.headers

    async def test_an_unknown_role_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.patch(
                f"/organizations/current/members/{ada}", json={"role": "owner"}
            )

        assert response.status_code == 422

    async def test_a_demoted_org_admin_can_then_be_demoted_in_the_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The way out of the workspace's 409: demote in the organization,
        then in the workspace."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "org_admin")}
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            refused = await client.patch(
                f"/tenants/{tenant_id}/members/{bob}", json={"role": "member"}
            )
            in_organization = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "member"}
            )
            in_workspace = await client.patch(
                f"/tenants/{tenant_id}/members/{bob}", json={"role": "member"}
            )

        assert refused.status_code == 409
        assert in_organization.status_code == 200, in_organization.text
        assert in_workspace.status_code == 200, in_workspace.text
        assert in_workspace.json()["role"] == "member"


async def _operator(session_factory: async_sessionmaker[AsyncSession]) -> str:
    operator_id = _name("operator")
    async with session_factory() as session:
        session.add(
            User(
                id=operator_id,
                name=operator_id,
                email=f"{operator_id}@example.invalid",
                role="admin",
            )
        )
        await session.commit()
    return operator_id


async def _events(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    action: AuditAction,
) -> list[AuditEvent]:
    async with tenant_session(session_factory, tenant_id) as session:
        return list(
            await session.scalars(select(AuditEvent).where(AuditEvent.action == action))
        )


async def _organization_events(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    action: OrganizationAuditAction,
) -> list[OrganizationAuditEvent]:
    """`action`'s events in the log of `tenant_id`'s organization."""
    async with tenant_session(session_factory, tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        assert tenant is not None
        return list(
            await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == tenant.organization_id,
                    OrganizationAuditEvent.action == action,
                )
            )
        )


class TestRemoving:
    async def test_someone_still_in_a_workspace_of_it_is_refused_by_name(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 409
        assert "Acme" in response.json()["detail"]

    async def test_someone_in_none_of_its_workspaces_is_removed_and_it_is_audited(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        async with tenant_session(session_factory, tenant_id) as session:
            await session.delete(await session.get(TenantMember, (tenant_id, bob)))
            await session.commit()

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")
            listed = await client.get("/organizations/current/members")

        assert response.status_code == 200, response.text
        assert [row["user_id"] for row in listed.json()] == [ada]
        [event] = await _organization_events(
            session_factory, tenant_id, OrganizationAuditAction.MEMBER_REMOVED
        )
        assert event.target_id == bob
        assert (
            await _events(session_factory, tenant_id, AuditAction.MEMBER_REMOVED) == []
        )

    @pytest.mark.parametrize("another_admin", [True, False])
    async def test_an_org_admin_leaves_while_another_remains(
        self, session_factory: async_sessionmaker[AsyncSession], another_admin: bool
    ) -> None:
        """As with their own role. Having stood in the workspace only as an
        organization admin, the session no longer names it once she leaves."""
        ada, bob, cy = _name("ada"), _name("bob"), _name("cy")
        tenant_id = await _workspace(session_factory, {cy: ("admin", "member")})
        organization_id = await _organization_id(session_factory, tenant_id)
        assert organization_id is not None
        async with session_factory() as session:
            for name, role in (
                (ada, "org_admin"),
                (bob, "org_admin" if another_admin else "member"),
            ):
                session.add(
                    User(
                        id=name, name=name, email=f"{name}@example.invalid", role="user"
                    )
                )
                await session.flush()
                session.add(
                    OrganizationMember(
                        organization_id=organization_id, user_id=name, role=role
                    )
                )
            await session.commit()

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{ada}")

        assert response.status_code == (200 if another_admin else 409), response.text
        async with session_factory() as session:
            left = await session.get(OrganizationMember, (organization_id, ada)) is None
        assert left is another_admin
        assert ("set-cookie" in response.headers) is another_admin


class TestTheWorkspaceRoster:
    async def test_lists_org_admins_with_no_membership_as_admin_via_the_organization(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob, cy = _name("ada"), _name("bob"), _name("cy")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "org_admin"),
                bob: ("member", "member"),
                cy: ("member", "org_admin"),
            },
        )
        async with tenant_session(session_factory, tenant_id) as session:
            await session.delete(await session.get(TenantMember, (tenant_id, cy)))
            await session.commit()

        async with _client(_app(session_factory), bob, tenant_id) as client:
            response = await client.get(f"/tenants/{tenant_id}/members")

        assert response.status_code == 200, response.text
        rows = {
            row["user_id"]: (
                row["role"],
                row["organization_role"],
                row["via_organization"],
            )
            for row in response.json()
        }
        assert rows == {
            ada: ("admin", "org_admin", False),
            bob: ("member", "member", False),
            cy: ("admin", "org_admin", True),
        }


class TestThePlatformOperator:
    async def test_entering_a_workspace_is_recorded_there(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        operator_id = await _operator(session_factory)

        async with _client(_app(session_factory), operator_id, None) as client:
            switched = await client.post(f"/tenants/{tenant_id}/switch")

        assert switched.status_code == 200, switched.text
        [event] = await _events(session_factory, tenant_id, AuditAction.PLATFORM_ACCESS)
        assert event.actor_user_id == operator_id
        assert event.details == {"event": "entered"}

    async def test_reads_are_not_recorded_and_every_write_is(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "member")}
        )
        operator_id = await _operator(session_factory)

        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            current = await client.get("/tenants/current")
            write = await client.patch(
                f"/tenants/{tenant_id}/members/{bob}", json={"role": "member"}
            )

        assert current.status_code == 200, current.text
        assert current.json()["administers"] is True
        assert write.status_code == 200, write.text
        [event] = await _events(session_factory, tenant_id, AuditAction.PLATFORM_ACCESS)
        assert event.details == {
            "event": "write",
            "method": "PATCH",
            "route": "/tenants/{tenant_id}/members/{user_id}",
        }

    async def test_an_operator_there_through_a_role_is_not_marked(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A self-hosted server's operator is its first organization's
        `org_admin`, and is there as that."""
        operator_id = await _operator(session_factory)
        bob = _name("bob")
        tenant_id = await _workspace(session_factory, {bob: ("member", "member")})
        async with session_factory() as session:
            tenant = await session.get(Tenant, tenant_id)
            assert tenant is not None and tenant.organization_id is not None
            session.add(
                OrganizationMember(
                    organization_id=tenant.organization_id,
                    user_id=operator_id,
                    role="org_admin",
                )
            )
            await session.commit()

        async with _client(_app(session_factory), operator_id, None) as client:
            await client.post(f"/tenants/{tenant_id}/switch")
        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            write = await client.patch(
                f"/tenants/{tenant_id}/members/{bob}", json={"role": "admin"}
            )

        assert write.status_code == 200, write.text
        assert (
            await _events(session_factory, tenant_id, AuditAction.PLATFORM_ACCESS) == []
        )

    async def test_restores_an_org_admin_only_where_there_is_none(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bob, cy = _name("bob"), _name("cy")
        orphaned = await _workspace(session_factory, {bob: ("admin", "member")})
        governed = await _workspace(
            session_factory,
            {cy: ("admin", "org_admin"), _name("dee"): ("member", "member")},
        )
        operator_id = await _operator(session_factory)

        async with _client(_app(session_factory), operator_id, orphaned) as client:
            restored = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )
        async with _client(_app(session_factory), operator_id, governed) as client:
            refused = await client.get("/organizations/current/members")

        assert restored.status_code == 200, restored.text
        assert restored.json()["role"] == "org_admin"
        assert refused.status_code == 403
        [event] = await _events(session_factory, orphaned, AuditAction.PLATFORM_ACCESS)
        assert event.details is not None and event.details["method"] == "PATCH"
        [changed] = await _organization_events(
            session_factory, orphaned, OrganizationAuditAction.ROLE_CHANGED
        )
        assert changed.actor_user_id == operator_id
        assert changed.details is not None
        assert changed.details["platform_access"] is True

    async def test_an_operator_in_the_organization_may_restore_themselves(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """They may make themselves its `org_admin`, as anyone else."""
        op = _name("op")
        tenant_id = await _workspace(session_factory, {op: ("member", "member")})
        async with session_factory() as session:
            operator = await session.get(User, op)
            assert operator is not None
            operator.role = "admin"
            await session.commit()

        async with _client(_app(session_factory), op, tenant_id) as client:
            [row] = (await client.get("/organizations/current/members")).json()
            restored = await client.patch(
                f"/organizations/current/members/{op}", json={"role": "org_admin"}
            )

        assert (row["can_change_role"], row["can_remove"]) == (True, False)
        assert restored.status_code == 200, restored.text
        assert restored.json()["role"] == "org_admin"
        # Now its only `org_admin`, their own row says why they may neither
        # step down nor leave yet.
        assert (
            restored.json()["can_change_role"],
            restored.json()["can_remove"],
        ) == (False, False)
        assert restored.json()["change_role_blocked_reason"] == (
            LAST_ORGANIZATION_ADMIN_REFUSAL
        )

    async def test_once_the_operator_restores_someone_else_their_way_in_closes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bob = _name("bob")
        tenant_id = await _workspace(session_factory, {bob: ("member", "member")})
        operator_id = await _operator(session_factory)

        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            restored = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )

        assert restored.status_code == 200, restored.text
        flags = restored.json()
        assert (
            flags["can_change_role"],
            flags["can_grant_org_admin"],
            flags["can_remove"],
        ) == (False, False, False)


async def _user(session_factory: async_sessionmaker[AsyncSession], role: str) -> str:
    user_id = _name("newcomer")
    async with session_factory() as session:
        session.add(
            User(
                id=user_id,
                name=user_id,
                email=f"{user_id}@example.invalid",
                role=role,
                email_verified_at=datetime.now(UTC),
            )
        )
        await session.commit()
    return user_id


async def _organization_id(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> str | None:
    async with tenant_session(session_factory, tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
    assert tenant is not None
    return tenant.organization_id


async def _workspaces_created(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> int:
    async with session_factory() as session:
        user = await session.get(User, user_id)
    assert user is not None
    return user.workspaces_created


class TestCreatingAnOrganization:
    async def test_a_new_organization_and_a_workspace_in_one_are_reported(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service, sink = recording_telemetry()
        monkeypatch.setattr(workspace_creation, "current_telemetry", lambda: service)
        ada = await _user(session_factory, "user")

        async with _client(
            _app(session_factory, one_organization_one_workspace=False), ada, None
        ) as client:
            created = await client.post(
                "/organizations", json={"name": "Acme", "workspace_name": "Research"}
            )
        assert created.status_code == 201, created.text
        async with _client(
            _app(session_factory, one_organization_one_workspace=False),
            ada,
            created.json()["workspace"]["id"],
        ) as client:
            another = await client.post(
                "/organizations/current/workspaces", json={"name": "Design"}
            )
        assert another.status_code == 201, another.text

        assert sink.events("workspace_created") == [
            {"new_organization": True, "is_first_workspace": True},
            {"new_organization": False, "is_first_workspace": False},
        ]
        assert sink.events("workspace_member_joined") == [
            {"via": "created", "role": "admin"},
            {"via": "created", "role": "admin"},
        ]
        # As Ada, whose request it was.
        assert len({record.identity["user_id"] for record in sink.sent}) == 1

    async def test_anyone_signed_in_creates_one_with_its_first_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _user(session_factory, "user")

        async with _client(_app(session_factory), ada, None) as client:
            response = await client.post(
                "/organizations", json={"name": "Acme", "workspace_name": "Research"}
            )

        assert response.status_code == 201, response.text
        body = response.json()
        organization, workspace = body["organization"], body["workspace"]
        assert (organization["name"], organization["slug"], organization["role"]) == (
            "Acme",
            "acme",
            "org_admin",
        )
        assert (workspace["name"], workspace["role"]) == ("Research", "admin")
        assert workspace["organization_id"] == organization["id"]
        assert (
            await _organization_id(session_factory, workspace["id"])
            == (organization["id"])
        )
        token = response.cookies.get("switch_auth")
        assert token is not None
        assert decode_jwt(token, _KEYRING)["tenant_id"] == workspace["id"]
        assert await _workspaces_created(session_factory, ada) == 1
        async with tenant_session(session_factory, workspace["id"]) as session:
            membership = await session.get(TenantMember, (workspace["id"], ada))
            organization_member = await session.get(
                OrganizationMember, (organization["id"], ada)
            )
        assert membership is not None and membership.role == "admin"
        assert organization_member is not None
        assert organization_member.role == "org_admin"
        async with tenant_session(session_factory, workspace["id"]) as session:
            logged = [
                (event.action, event.target_id)
                for event in await session.scalars(
                    select(OrganizationAuditEvent).order_by(
                        OrganizationAuditEvent.occurred_at
                    )
                )
                if event.organization_id == organization["id"]
            ]
        assert logged == [
            (OrganizationAuditAction.ORGANIZATION_CREATED, organization["id"]),
            (OrganizationAuditAction.WORKSPACE_CREATED, workspace["id"]),
        ]

    async def test_the_first_workspace_takes_the_organization_name_by_default(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _user(session_factory, "user")

        async with _client(_app(session_factory), ada, None) as client:
            response = await client.post("/organizations", json={"name": "Globex"})

        assert response.status_code == 201, response.text
        assert response.json()["workspace"]["name"] == "Globex"

    async def test_an_unusable_workspace_name_is_refused_before_anything_is_written(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _user(session_factory, "user")
        name = _name("Nameless")

        async with _client(_app(session_factory), ada, None) as client:
            response = await client.post(
                "/organizations", json={"name": name, "workspace_name": "!!!"}
            )

        assert response.status_code == 400
        async with session_factory() as session:
            assert (
                await session.scalar(
                    select(Organization).where(Organization.name == name)
                )
                is None
            )
        assert await _workspaces_created(session_factory, ada) == 0

    async def test_invite_only_sign_up_refuses_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _user(session_factory, "user")

        app = _app(session_factory, signup_mode="invite_only")
        async with _client(app, ada, None) as client:
            response = await client.post("/organizations", json={"name": "Initech"})

        assert response.status_code == 403
        assert await _workspaces_created(session_factory, ada) == 0

    async def test_starts_the_cloud_machine_in_it_once_the_license_is_accepted(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Signing up accepts the license before there is a workspace to start
        the machine in, so creating the organization starts it."""
        warmed: list[tuple[str, str | None]] = []

        async def _warm(factory, user_id, tenant_id, config, settings) -> None:
            warmed.append((user_id, tenant_id))

        monkeypatch.setattr(organizations, "warm_after_sign_in", _warm)
        unaccepted = await _user(session_factory, "user")
        accepted = await _user(session_factory, "user")
        async with session_factory() as session:
            user = await session.get(User, accepted)
            assert user is not None
            await UserStore().record_license_acceptance(session, user, "v1")
            await session.commit()

        async with _client(_app(session_factory), unaccepted, None) as client:
            first = await client.post("/organizations", json={"name": _name("Acme")})
        assert first.status_code == 201, first.text
        assert warmed == []

        async with _client(_app(session_factory), accepted, None) as client:
            second = await client.post("/organizations", json={"name": _name("Acme")})
        assert second.status_code == 201, second.text
        assert warmed == [(accepted, second.json()["workspace"]["id"])]


class TestCreatingAWorkspace:
    async def test_an_org_admin_adds_one_to_the_organization(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("member", "org_admin")})

        async with _client(
            _app(session_factory, one_organization_one_workspace=False), ada, tenant_id
        ) as client:
            response = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )

        assert response.status_code == 201, response.text
        workspace = response.json()
        organization_id = await _organization_id(session_factory, tenant_id)
        assert workspace["organization_id"] == organization_id
        assert await _organization_id(session_factory, workspace["id"]) == (
            organization_id
        )
        assert workspace["role"] == "admin"
        # The session stays in the workspace it was in.
        assert response.cookies.get("switch_auth") is None
        assert await _workspaces_created(session_factory, ada) == 1
        [event] = await _events(
            session_factory, workspace["id"], AuditAction.TENANT_CREATED
        )
        assert event.actor_user_id == ada
        [added] = await _organization_events(
            session_factory, tenant_id, OrganizationAuditAction.WORKSPACE_CREATED
        )
        assert (added.actor_user_id, added.target_id) == (ada, workspace["id"])
        assert (
            await _organization_events(
                session_factory, tenant_id, OrganizationAuditAction.ORGANIZATION_CREATED
            )
            == []
        )
        async with tenant_session(session_factory, workspace["id"]) as session:
            membership = await session.get(TenantMember, (workspace["id"], ada))
        assert membership is not None and membership.role == "admin"

    async def test_a_workspace_admin_who_is_no_org_admin_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "member")}
        )

        async with _client(_app(session_factory), bob, tenant_id) as client:
            response = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )

        assert response.status_code == 403
        assert await _workspaces_created(session_factory, bob) == 0

    async def test_invite_only_sign_up_does_not_stop_an_org_admin(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})

        app = _app(
            session_factory,
            signup_mode="invite_only",
            one_organization_one_workspace=False,
        )
        async with _client(app, ada, tenant_id) as client:
            response = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )

        assert response.status_code == 201, response.text

    async def test_it_counts_against_the_creator_allowance(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})

        app = _app(
            session_factory,
            max_workspaces_per_user=1,
            one_organization_one_workspace=False,
        )
        async with _client(app, ada, tenant_id) as client:
            first = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )
            second = await client.post(
                "/organizations/current/workspaces", json={"name": "Third"}
            )

        assert first.status_code == 201, first.text
        assert second.status_code == 403

    async def test_concurrent_workspace_requests_cannot_exceed_allowance(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})

        app = _app(
            session_factory,
            max_workspaces_per_user=1,
            one_organization_one_workspace=False,
        )
        async with _client(app, ada, tenant_id) as client:
            responses = await asyncio.gather(
                *(
                    client.post(
                        "/organizations/current/workspaces",
                        json={"name": f"Burst {i}"},
                    )
                    for i in range(5)
                )
            )

        codes = sorted(r.status_code for r in responses)
        assert codes.count(201) == 1
        assert set(codes) - {201} <= {403, 409}
        assert await _workspaces_created(session_factory, ada) == 1

    async def test_concurrent_organization_requests_cannot_exceed_allowance(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _user(session_factory, "user")

        app = _app(session_factory, max_workspaces_per_user=1)
        async with _client(app, ada, None) as client:
            responses = await asyncio.gather(
                *(
                    client.post(
                        "/organizations",
                        json={"name": f"Org {i}", "workspace_name": f"Workspace {i}"},
                    )
                    for i in range(5)
                )
            )

        codes = sorted(r.status_code for r in responses)
        assert codes.count(201) == 1
        assert set(codes) - {201} <= {403, 409}
        assert await _organizations_created(session_factory, ada) == 1
        assert await _workspaces_created(session_factory, ada) == 1


async def _organizations_created(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> int:
    async with session_factory() as session:
        user = await session.get(User, user_id)
    assert user is not None
    return user.organizations_created


async def _organizations_named(
    session_factory: async_sessionmaker[AsyncSession], name: str
) -> int:
    async with session_factory() as session:
        return len(
            (
                await session.scalars(
                    select(Organization).where(Organization.name == name)
                )
            ).all()
        )


class TestOneOrganizationOneWorkspace:
    async def test_someone_who_created_one_is_refused_another(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _user(session_factory, "user")
        again = _name("Again")
        app = _app(session_factory)

        async with _client(app, ada, None) as client:
            first = await client.post("/organizations", json={"name": "Acme"})
        assert first.status_code == 201, first.text
        async with _client(app, ada, first.json()["workspace"]["id"]) as client:
            second = await client.post("/organizations", json={"name": again})
            legacy = await client.post("/tenants", json={"name": again})

        assert (second.status_code, second.json()["detail"]) == (
            409,
            SECOND_ORGANIZATION_REFUSAL,
        )
        assert (legacy.status_code, legacy.json()["detail"]) == (
            409,
            SECOND_ORGANIZATION_REFUSAL,
        )
        assert await _organizations_named(session_factory, again) == 0
        assert await _organizations_created(session_factory, ada) == 1
        assert await _workspaces_created(session_factory, ada) == 1

    async def test_belonging_to_another_organization_does_not_count(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Invited in, and even made its `org_admin`, someone has still
        created none, so they may create their own."""
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("member", "org_admin")})

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.post("/organizations", json={"name": "Globex"})

        assert response.status_code == 201, response.text
        assert await _organizations_created(session_factory, ada) == 1

    async def test_an_org_admin_is_refused_a_second_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        name = _name("Second")

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.post(
                "/organizations/current/workspaces", json={"name": name}
            )

        assert (response.status_code, response.json()["detail"]) == (
            409,
            SECOND_WORKSPACE_REFUSAL,
        )
        async with session_factory() as session:
            assert (
                await session.scalar(select(Tenant).where(Tenant.name == name))
            ) is None
        assert await _workspaces_created(session_factory, ada) == 0

    async def test_the_operator_may_still_create_both(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        operator = await _operator(session_factory)
        app = _app(session_factory)

        async with _client(app, operator, None) as client:
            first = await client.post("/organizations", json={"name": "Initech"})
            second = await client.post("/organizations", json={"name": "Umbrella"})
        assert first.status_code == 201, first.text
        assert second.status_code == 201, second.text
        async with _client(app, operator, first.json()["workspace"]["id"]) as client:
            added = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )

        assert added.status_code == 201, added.text
        assert added.json()["organization_id"] == first.json()["organization"]["id"]

    async def test_turned_off_an_org_admin_adds_workspaces_and_organizations(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _user(session_factory, "user")
        app = _app(session_factory, one_organization_one_workspace=False)

        async with _client(app, ada, None) as client:
            acme = await client.post("/organizations", json={"name": "Acme"})
        assert acme.status_code == 201, acme.text
        async with _client(app, ada, acme.json()["workspace"]["id"]) as client:
            added = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )
            globex = await client.post("/organizations", json={"name": "Globex"})

        assert added.status_code == 201, added.text
        assert globex.status_code == 201, globex.text
        assert await _organizations_created(session_factory, ada) == 2


def _deployment_config(flags: str, setting: bool | None) -> SwitchConfig:
    """A real server config, so the rule is resolved as the server resolves
    it: unset follows the deployment, an explicit value wins."""
    return SwitchConfig(  # type: ignore[arg-type]
        db_host="db",
        db_port="5432",
        db_user="postgres",
        db_password="placeholder",  # gitleaks:allow
        db_name="switch",
        id_server_name="switch.local",
        agent_registration_token="token",
        secret_keys="test:" + "organization-routes-test-secret-" + "0" * 32,
        gateway_admin_email="admin@example.com",
        gateway_admin_password="placeholder",  # gitleaks:allow
        gateway_signup_mode="open",
        feature_flags_enabled=flags,
        managed_by_console=False,
        gateway_one_organization_one_workspace=setting,
    )


_DEPLOYMENTS = pytest.mark.parametrize(
    ("flags", "setting", "refused"),
    [
        pytest.param("switch_cloud", None, True, id="unset-on-switch-cloud"),
        pytest.param("", None, False, id="unset-self-hosted"),
        pytest.param("", True, True, id="true-self-hosted"),
        pytest.param("switch_cloud", False, False, id="false-on-switch-cloud"),
    ],
)


class TestTheRuleFollowsTheDeployment:
    @_DEPLOYMENTS
    async def test_a_second_organization(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        flags: str,
        setting: bool | None,
        refused: bool,
    ) -> None:
        ada = await _user(session_factory, "user")
        app = _app(session_factory)
        config = _deployment_config(flags, setting)
        app.dependency_overrides[gw_deps.get_config] = lambda: config

        async with _client(app, ada, None) as client:
            first = await client.post("/organizations", json={"name": "Acme"})
        assert first.status_code == 201, first.text
        async with _client(app, ada, first.json()["workspace"]["id"]) as client:
            second = await client.post("/organizations", json={"name": _name("Again")})

        if refused:
            assert (second.status_code, second.json()["detail"]) == (
                409,
                SECOND_ORGANIZATION_REFUSAL,
            )
        else:
            assert second.status_code == 201, second.text
        assert await _organizations_created(session_factory, ada) == (
            1 if refused else 2
        )

    @_DEPLOYMENTS
    async def test_a_second_workspace(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        flags: str,
        setting: bool | None,
        refused: bool,
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        app = _app(session_factory)
        config = _deployment_config(flags, setting)
        app.dependency_overrides[gw_deps.get_config] = lambda: config

        async with _client(app, ada, tenant_id) as client:
            response = await client.post(
                "/organizations/current/workspaces", json={"name": _name("Second")}
            )

        if refused:
            assert (response.status_code, response.json()["detail"]) == (
                409,
                SECOND_WORKSPACE_REFUSAL,
            )
        else:
            assert response.status_code == 201, response.text
        assert await _workspaces_created(session_factory, ada) == (0 if refused else 1)

    @_DEPLOYMENTS
    def test_the_session_flags(
        self, flags: str, setting: bool | None, refused: bool
    ) -> None:
        tenant = TenantMembershipResponse(
            id="tenant-a",
            slug="tenant-a",
            name="Acme",
            role="admin",
            organization_role="org_admin",
            organization_id="org-a",
            archived_at=None,
        )
        user = User(
            id="ada",
            name="Ada",
            email="ada@example.invalid",
            role="user",
            workspaces_created=1,
            organizations_created=1,
        )

        state = describe_session_state(
            _deployment_config(flags, setting),
            user,
            tenant,
            [tenant],
            True,
            False,
            False,
            linked_organization=False,
            directory_organizations="not_asked",
        )

        assert state.can_create_workspace is not refused
        assert state.can_add_workspace is not refused
        assert state.one_workspace_per_organization is refused


class TestListingOrganizationsAndWorkspaces:
    async def test_an_org_admin_sees_every_workspace_and_a_member_their_own(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        app = _app(session_factory, one_organization_one_workspace=False)
        async with _client(app, ada, tenant_id) as client:
            created = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )
            assert created.status_code == 201, created.text
            as_admin = await client.get("/organizations/current/workspaces")
        async with _client(app, bob, tenant_id) as client:
            as_member = await client.get("/organizations/current/workspaces")

        assert as_admin.status_code == 200, as_admin.text
        assert {row["id"] for row in as_admin.json()} == {
            tenant_id,
            created.json()["id"],
        }
        assert as_member.status_code == 200, as_member.text
        assert [row["id"] for row in as_member.json()] == [tenant_id]

    async def test_each_workspace_comes_with_its_counts_and_admins(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Counted as each list counts them; admins by membership only, since
        an org admin administers every workspace without being named."""
        ada, carol, bob = _name("ada"), _name("carol"), _name("bob")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "org_admin"),
                carol: ("admin", "member"),
                bob: ("member", "member"),
            },
        )
        async with tenant_session(session_factory, tenant_id) as session:
            session.add(Room(transport_room_id="!open", name="Open", description=""))
            session.add(
                Room(
                    transport_room_id="!gone",
                    name="Gone",
                    description="",
                    archived_at=datetime.now(UTC),
                )
            )
            await session.commit()
        app = _app(session_factory)

        async with _client(app, ada, tenant_id) as client:
            response = await client.get("/organizations/current/workspaces")

        assert response.status_code == 200, response.text
        [row] = response.json()
        assert row["id"] == tenant_id
        assert (row["users"], row["agents"], row["rooms"]) == (3, 0, 1)
        assert row["admins"] == [carol]
        assert row["created_at"]

    async def test_a_member_is_told_only_of_their_own_agents_and_the_rooms_they_may_read(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A private room they are not in is not counted to them, nor another
        person's agent: as their own Rooms and Agents lists hold them. The
        organization's admin is counted every agent, and still only the rooms
        they may read."""
        ada, carol, bob = _name("ada"), _name("carol"), _name("bob")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "org_admin"),
                carol: ("admin", "member"),
                bob: ("member", "member"),
            },
        )
        async with tenant_session(session_factory, tenant_id) as session:
            session.add(Room(transport_room_id="!open", name="Open", description=""))
            session.add(
                Room(
                    transport_room_id="!private",
                    name="Leadership",
                    description="",
                    owner_id=carol,
                    read_visibility="private",
                    write_visibility="private",
                )
            )
            await session.commit()
        await _agent(session_factory, tenant_id, carol)
        await _agent(session_factory, tenant_id, bob)
        app = _app(session_factory)

        counts: dict[str, tuple[int, int, int]] = {}
        for who in (ada, bob):
            async with _client(app, who, tenant_id) as client:
                response = await client.get("/organizations/current/workspaces")
            assert response.status_code == 200, response.text
            [row] = response.json()
            counts[who] = (row["users"], row["agents"], row["rooms"])

        assert counts == {ada: (3, 2, 1), bob: (3, 1, 1)}

    async def test_the_platform_operator_sees_every_workspace_of_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """There on the operator flag alone, the operator may enter every
        workspace of the organization, and is shown each as its admin."""
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        app = _app(session_factory, one_organization_one_workspace=False)
        async with _client(app, ada, tenant_id) as client:
            created = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )
            assert created.status_code == 201, created.text
        operator = await _operator(session_factory)

        async with _client(app, operator, tenant_id) as client:
            response = await client.get("/organizations/current/workspaces")

        assert response.status_code == 200, response.text
        assert {(row["id"], row["role"]) for row in response.json()} == {
            (tenant_id, "admin"),
            (created.json()["id"], "admin"),
        }

    async def test_the_caller_sees_each_of_their_organizations_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Made before one organization with one workspace was the rule, and
        listed, and entered, as before once it is."""
        ada = await _user(session_factory, "user")
        before = _app(session_factory, one_organization_one_workspace=False)
        async with _client(before, ada, None) as client:
            acme = await client.post("/organizations", json={"name": "Acme"})
            assert acme.status_code == 201, acme.text
        acme_workspace = acme.json()["workspace"]["id"]
        async with _client(before, ada, acme_workspace) as client:
            second = await client.post(
                "/organizations/current/workspaces", json={"name": "Second"}
            )
            assert second.status_code == 201, second.text
            globex = await client.post("/organizations", json={"name": "Globex"})
            assert globex.status_code == 201, globex.text
        ruled = _app(session_factory)
        async with _client(ruled, ada, acme_workspace) as client:
            listed = await client.get("/organizations")
            workspaces = await client.get("/organizations/current/workspaces")
        async with _client(ruled, ada, globex.json()["workspace"]["id"]) as client:
            entered = await client.get("/organizations/current")

        assert workspaces.status_code == 200, workspaces.text
        assert {row["id"] for row in workspaces.json()} == {
            acme_workspace,
            second.json()["id"],
        }
        assert entered.status_code == 200, entered.text
        assert entered.json()["name"] == "Globex"

        assert listed.status_code == 200, listed.text
        assert [(row["name"], row["role"]) for row in listed.json()] == [
            ("Acme", "org_admin"),
            ("Globex", "org_admin"),
        ]


class TestTheOrganizationAuditLog:
    async def test_an_org_admin_reads_it_newest_first(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            for role in ("org_admin", "member"):
                changed = await client.patch(
                    f"/organizations/current/members/{bob}", json={"role": role}
                )
                assert changed.status_code == 200, changed.text
            response = await client.get("/organizations/current/audit-events")
            older = await client.get(
                "/organizations/current/audit-events",
                params={"before": response.json()[0]["occurred_at"]},
            )

        assert response.status_code == 200, response.text
        assert [
            (row["details"]["from"], row["details"]["to"]) for row in response.json()
        ] == [
            ("org_admin", "member"),
            ("member", "org_admin"),
        ]
        assert [row["id"] for row in older.json()] == [response.json()[1]["id"]]

    async def test_a_workspace_admin_who_is_no_org_admin_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "member")}
        )

        async with _client(_app(session_factory), bob, tenant_id) as client:
            response = await client.get("/organizations/current/audit-events")

        assert response.status_code == 403


class TestTheCurrentOrganization:
    async def test_a_member_and_the_operator_are_told_its_name(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bob = _name("bob")
        tenant_id = await _workspace(session_factory, {bob: ("member", "member")})
        operator_id = await _operator(session_factory)

        async with _client(_app(session_factory), bob, tenant_id) as client:
            as_member = await client.get("/organizations/current")
        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            as_operator = await client.get("/organizations/current")

        assert as_member.status_code == 200, as_member.text
        assert (as_member.json()["name"], as_member.json()["role"]) == (
            "Acme",
            "member",
        )
        assert as_operator.status_code == 200, as_operator.text
        assert as_operator.json()["role"] is None
        assert as_member.json()["members_from_directory"] is False


class TestNamesInTheOrganizationAuditLog:
    async def test_people_no_longer_members_are_named(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The operator who restored an admin was never a member, and a
        removed member no longer is; both are named all the same."""
        bob, cy = _name("bob"), _name("cy")
        tenant_id = await _workspace(
            session_factory, {bob: ("admin", "member"), cy: ("member", "member")}
        )
        operator_id = await _operator(session_factory)
        app = _app(session_factory)
        async with _client(app, operator_id, tenant_id) as client:
            restored = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )
            assert restored.status_code == 200, restored.text
        async with tenant_session(session_factory, tenant_id) as session:
            membership = await session.get(TenantMember, (tenant_id, cy))
            assert membership is not None
            await session.delete(membership)
            await session.commit()
        async with _client(app, bob, tenant_id) as client:
            removed = await client.delete(f"/organizations/current/members/{cy}")
            assert removed.status_code == 200, removed.text
            response = await client.get("/organizations/current/audit-events")

        assert response.status_code == 200, response.text
        by_action = {row["action"]: row for row in response.json()}
        assert by_action["organization.role_changed"]["actor_name"] == operator_id
        assert by_action["organization.member_removed"]["target_name"] == cy
        assert by_action["organization.member_removed"]["actor_name"] == bob


class TestMarkingTheOperatorsOrganizationChanges:
    """`platform_access` on an organization event follows the organization's
    own decision, not whether the operator administers the bound workspace."""

    async def _operator_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tenant_id: str,
        *,
        workspace_role: str,
        organization_role: str | None,
    ) -> str:
        operator_id = await _operator(session_factory)
        async with tenant_session(session_factory, tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
            assert tenant is not None and tenant.organization_id is not None
            session.add(
                TenantMember(
                    tenant_id=tenant_id, user_id=operator_id, role=workspace_role
                )
            )
            if organization_role is not None:
                session.add(
                    OrganizationMember(
                        organization_id=tenant.organization_id,
                        user_id=operator_id,
                        role=organization_role,
                    )
                )
            await session.commit()
        return operator_id

    async def test_restoring_an_admin_is_marked_though_the_operator_administers_the_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bob = _name("bob")
        tenant_id = await _workspace(session_factory, {bob: ("member", "member")})
        operator_id = await self._operator_in(
            session_factory, tenant_id, workspace_role="admin", organization_role=None
        )

        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            restored = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )

        assert restored.status_code == 200, restored.text
        [event] = await _organization_events(
            session_factory, tenant_id, OrganizationAuditAction.ROLE_CHANGED
        )
        assert event.details is not None
        assert event.details.get("platform_access") is True

    async def test_a_change_made_as_org_admin_is_not_marked(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bob = _name("bob")
        tenant_id = await _workspace(session_factory, {bob: ("member", "member")})
        operator_id = await self._operator_in(
            session_factory,
            tenant_id,
            workspace_role="member",
            organization_role="org_admin",
        )

        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            changed = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )

        assert changed.status_code == 200, changed.text
        [event] = await _organization_events(
            session_factory, tenant_id, OrganizationAuditAction.ROLE_CHANGED
        )
        assert event.details is not None
        assert "platform_access" not in event.details


async def _second_workspace(
    session_factory: async_sessionmaker[AsyncSession], beside: str
) -> str:
    """Another workspace in `beside`'s organization, with nobody in it."""
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        first = await session.get(Tenant, beside)
        assert first is not None
        session.add(
            Tenant(
                id=tenant_id,
                slug=tenant_id,
                name="Acme Two",
                organization_id=first.organization_id,
            )
        )
        await session.commit()
    return tenant_id


async def _personal_key(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, user_id: str
) -> str:
    key_hash = uuid.uuid4().hex
    async with session_factory() as session:
        session.add(
            ApiKey(
                tenant_id=tenant_id,
                user_id=user_id,
                key_hash=key_hash,
                encrypted_key="unused-in-tests",
                label="test-key",
                type="registration",
            )
        )
        await session.commit()
    return key_hash


async def _agent(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, owner_id: str
) -> str:
    name = f"agent-{uuid.uuid4().hex[:6]}"
    async with session_factory() as session:
        client = Client(
            tenant_id=tenant_id,
            transport_user_id=f"@bot-{uuid.uuid4().hex[:8]}:test",
            display_name="bot",
            type="agent",
        )
        session.add(client)
        await session.flush()
        key = ApiKey(
            tenant_id=tenant_id,
            user_id=owner_id,
            key_hash=uuid.uuid4().hex,
            encrypted_key="unused-in-tests",
            label="agent-key",
            type="agent",
        )
        session.add(key)
        await session.flush()
        session.add(
            Agent(
                tenant_id=tenant_id,
                name=name,
                description="test agent",
                agent_type="other",
                connector_type="claude-code",
                integration_profile={},
                client_id=client.id,
                api_key_id=key.id,
                owner_id=owner_id,
            )
        )
        await session.commit()
    return name


async def _key_exists(
    session_factory: async_sessionmaker[AsyncSession], key_hash: str
) -> bool:
    async with session_factory() as session:
        return (
            await session.scalar(select(ApiKey.id).where(ApiKey.key_hash == key_hash))
        ) is not None


class TestLosingOrgAdmin:
    """An `org_admin` stands in every workspace of the organization, including
    those they hold no membership row in. Demoting or removing them takes
    away what they made there, as removing a workspace member does."""

    async def test_demoting_removes_their_keys_where_they_had_no_membership(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        first = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "org_admin")}
        )
        second = await _second_workspace(session_factory, first)
        kept = await _personal_key(session_factory, first, bob)
        dropped = await _personal_key(session_factory, second, bob)

        async with _client(_app(session_factory), ada, first) as client:
            response = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "member"}
            )

        assert response.status_code == 200, response.text
        assert response.json()["role"] == "member"
        assert await _key_exists(session_factory, kept)
        assert not await _key_exists(session_factory, dropped)
        ended = await _events(
            session_factory, second, AuditAction.ORGANIZATION_ADMIN_ACCESS_ENDED
        )
        assert [
            (event.target_id, (event.details or {}).get("api_keys_deleted"))
            for event in ended
        ] == [(bob, 1)]

    async def test_demoting_is_refused_while_they_own_agents_there(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        first = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "org_admin")}
        )
        second = await _second_workspace(session_factory, first)
        await _agent(session_factory, second, bob)
        key = await _personal_key(session_factory, second, bob)

        async with _client(_app(session_factory), ada, first) as client:
            response = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "member"}
            )

        assert response.status_code == 409
        assert "Acme Two" in response.json()["detail"]
        assert await _key_exists(session_factory, key)
        organization_id = await _organization_id(session_factory, first)
        async with session_factory() as session:
            member = await session.get(OrganizationMember, (organization_id, bob))
            assert member is not None and member.role == "org_admin"

    async def test_removing_removes_their_keys_where_they_had_no_membership(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        first = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        second = await _second_workspace(session_factory, first)
        organization_id = await _organization_id(session_factory, first)
        assert organization_id is not None
        async with session_factory() as session:
            session.add(
                User(id=bob, name=bob, email=f"{bob}@example.invalid", role="user")
            )
            await session.flush()
            session.add(
                OrganizationMember(
                    organization_id=organization_id, user_id=bob, role="org_admin"
                )
            )
            await session.commit()
        dropped = await _personal_key(session_factory, second, bob)

        async with _client(_app(session_factory), ada, first) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 200, response.text
        assert not await _key_exists(session_factory, dropped)

    async def test_two_admins_demoting_each_other_at_once_leave_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "org_admin")}
        )
        app = _app(session_factory)

        async with (
            _client(app, ada, tenant_id) as as_ada,
            _client(app, bob, tenant_id) as as_bob,
        ):
            responses = await asyncio.gather(
                as_ada.patch(
                    f"/organizations/current/members/{bob}", json={"role": "member"}
                ),
                as_bob.patch(
                    f"/organizations/current/members/{ada}", json={"role": "member"}
                ),
            )

        # The refusal is 409 when the two overlap and the lock decides, and 403
        # when one finished before the other was authorized: either way, one.
        first, second = sorted(response.status_code for response in responses)
        assert first == 200 and second in (403, 409)
        organization_id = await _organization_id(session_factory, tenant_id)
        assert organization_id is not None
        async with session_factory() as session:
            admins = await OrganizationStore().count_admins(session, organization_id)
        assert admins == 1

    async def test_two_admins_removing_each_other_at_once_leave_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob, cy = _name("ada"), _name("bob"), _name("cy")
        first = await _workspace(session_factory, {cy: ("admin", "member")})
        organization_id = await _organization_id(session_factory, first)
        assert organization_id is not None
        async with session_factory() as session:
            for name in (ada, bob):
                session.add(
                    User(
                        id=name, name=name, email=f"{name}@example.invalid", role="user"
                    )
                )
                await session.flush()
                session.add(
                    OrganizationMember(
                        organization_id=organization_id, user_id=name, role="org_admin"
                    )
                )
            await session.commit()
        app = _app(session_factory)

        async with (
            _client(app, ada, first) as as_ada,
            _client(app, bob, first) as as_bob,
        ):
            responses = await asyncio.gather(
                as_ada.delete(f"/organizations/current/members/{bob}"),
                as_bob.delete(f"/organizations/current/members/{ada}"),
            )

        # The refusal is 409 when the two overlap and the lock decides, and 403
        # when one finished before the other was authorized: either way, one.
        first, second = sorted(response.status_code for response in responses)
        assert first == 200 and second in (403, 409)
        async with session_factory() as session:
            assert await OrganizationStore().count_admins(session, organization_id) == 1


async def _organization_of(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> str:
    async with tenant_session(session_factory, tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
        assert tenant is not None and tenant.organization_id is not None
        return tenant.organization_id


class TestTheLastOrgAdminUnderARace:
    """Two org admins demoting or removing each other at once. The first holds
    the admins' lock from before it takes anything away until its change
    commits, so the second waits, counts after it, and is refused with
    nothing of the other's taken away. The first is held while it ends the
    other's access, and the second sent then, so the wait is seen every time
    rather than when the timing allows."""

    @staticmethod
    async def _race(
        monkeypatch: pytest.MonkeyPatch,
        first: Callable[[], Awaitable[httpx.Response]],
        second: Callable[[], Awaitable[httpx.Response]],
    ) -> tuple[httpx.Response, httpx.Response, list[str]]:
        ended: list[str] = []
        entered, release = asyncio.Event(), asyncio.Event()
        end_access = organizations._end_access_through_organization

        async def held_once(*args: Any, **kwargs: Any) -> str | None:
            ended.append(kwargs["user_id"])
            if len(ended) == 1:
                entered.set()
                await release.wait()
            return await end_access(*args, **kwargs)

        monkeypatch.setattr(
            organizations, "_end_access_through_organization", held_once
        )
        first_task = asyncio.create_task(first())
        await entered.wait()
        second_task = asyncio.create_task(second())
        await asyncio.sleep(0.5)
        assert not second_task.done(), "the second did not wait for the first"
        release.set()
        return await first_task, await second_task, ended

    async def test_of_two_admins_demoting_each_other_the_second_takes_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "org_admin")}
        )
        organization_id = await _organization_id(session_factory, tenant_id)
        assert organization_id is not None
        app = _app(session_factory)

        async with (
            _client(app, ada, tenant_id) as as_ada,
            _client(app, bob, tenant_id) as as_bob,
        ):
            first, second, ended = await self._race(
                monkeypatch,
                lambda: as_ada.patch(
                    f"/organizations/current/members/{bob}", json={"role": "member"}
                ),
                lambda: as_bob.patch(
                    f"/organizations/current/members/{ada}", json={"role": "member"}
                ),
            )

        assert first.status_code == 200, first.text
        assert second.status_code == 409, second.text
        assert "last organization admin" in second.json()["detail"]
        assert ended == [bob]
        async with session_factory() as session:
            assert await OrganizationStore().count_admins(session, organization_id) == 1

    async def test_of_two_admins_removing_each_other_the_second_takes_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ada, bob, cy = _name("ada"), _name("bob"), _name("cy")
        tenant_id = await _workspace(session_factory, {cy: ("admin", "member")})
        organization_id = await _organization_id(session_factory, tenant_id)
        assert organization_id is not None
        async with session_factory() as session:
            for name in (ada, bob):
                session.add(
                    User(
                        id=name, name=name, email=f"{name}@example.invalid", role="user"
                    )
                )
                await session.flush()
                session.add(
                    OrganizationMember(
                        organization_id=organization_id, user_id=name, role="org_admin"
                    )
                )
            await session.commit()
        app = _app(session_factory)

        async with (
            _client(app, ada, tenant_id) as as_ada,
            _client(app, bob, tenant_id) as as_bob,
        ):
            first, second, ended = await self._race(
                monkeypatch,
                lambda: as_ada.delete(f"/organizations/current/members/{bob}"),
                lambda: as_bob.delete(f"/organizations/current/members/{ada}"),
            )

        assert first.status_code == 200, first.text
        assert second.status_code == 409, second.text
        assert "last organization admin" in second.json()["detail"]
        assert ended == [bob]
        async with session_factory() as session:
            assert await OrganizationStore().count_admins(session, organization_id) == 1


class TestIssues:
    """What needs an organization admin's attention, read from how things
    stand: an issue is gone once fixed."""

    async def test_a_healthy_organization_has_none(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.get("/organizations/current/issues")

        assert response.status_code == 200, response.text
        assert response.json() == []

    async def test_a_workspace_without_an_admin_until_one_is_made(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The organization's admin administers the workspace, but a workspace
        keeps an admin of its own, as the last-admin guard holds it to."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            before = await client.get("/organizations/current/issues")
            async with tenant_session(session_factory, tenant_id) as session:
                member = await session.get(TenantMember, (tenant_id, bob))
                assert member is not None
                member.role = "admin"
                await session.commit()
            after = await client.get("/organizations/current/issues")

        assert before.json() == [
            {
                "kind": "workspace_without_admin",
                "workspace_id": tenant_id,
                "workspace_name": "Acme",
                "agents": [],
            }
        ]
        assert after.json() == []

    async def test_agents_whose_owner_can_no_longer_act_for_them(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Bob left the workspace and the organization; his agent stayed.
        Ada's own agent, held as the organization's admin with no membership
        row, is no issue, nor is one the platform operator made, who may act
        in any workspace."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        operator_id = await _operator(session_factory)
        bobs_agent = await _agent(session_factory, tenant_id, bob)
        await _agent(session_factory, tenant_id, ada)
        await _agent(session_factory, tenant_id, operator_id)
        organization_id = await _organization_of(session_factory, tenant_id)
        async with tenant_session(session_factory, tenant_id) as session:
            await session.delete(await session.get(TenantMember, (tenant_id, bob)))
            await session.delete(await session.get(TenantMember, (tenant_id, ada)))
            await session.delete(
                await session.get(OrganizationMember, (organization_id, bob))
            )
            await session.commit()

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.get("/organizations/current/issues")

        [stranded] = [
            issue
            for issue in response.json()
            if issue["kind"] == "agents_without_acting_owner"
        ]
        assert stranded["workspace_id"] == tenant_id
        assert stranded["agents"] == [bobs_agent]

    async def test_a_deleted_workos_organization_until_another_is_linked(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Only a deletion of the WorkOS organization followed now counts,
        whatever order the audit log has it in."""
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        organization_id = await _organization_of(session_factory, tenant_id)
        deleted_id, other_id = _name("org_workos"), _name("org_workos")

        async def follow(workos_organization_id: str) -> None:
            async with session_factory() as session:
                organization = await session.get(Organization, organization_id)
                assert organization is not None
                organization.workos_organization_id = workos_organization_id
                await session.commit()

        async with session_factory() as session:
            for reported in (deleted_id, other_id):
                session.add(
                    OrganizationAuditEvent(
                        organization_id=organization_id,
                        actor_user_id=None,
                        action=OrganizationAuditAction.DIRECTORY_CONFLICT,
                        target_type="organization",
                        target_id=organization_id,
                        details={
                            "kind": "directory_organization_deleted",
                            "workos_organization_id": reported,
                        },
                    )
                )
            await session.commit()

        async with _client(_app(session_factory), ada, tenant_id) as client:
            await follow(deleted_id)
            deleted = await client.get("/organizations/current/issues")
            await follow(_name("org_workos"))
            relinked = await client.get("/organizations/current/issues")

        assert [issue["kind"] for issue in deleted.json()] == [
            "directory_organization_deleted"
        ]
        assert relinked.json() == []

    async def test_with_no_org_admin_the_operator_is_told(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bob = _name("bob")
        tenant_id = await _workspace(session_factory, {bob: ("admin", "member")})
        operator_id = await _operator(session_factory)

        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            response = await client.get("/organizations/current/issues")

        assert response.status_code == 200, response.text
        assert [issue["kind"] for issue in response.json()] == ["no_org_admin"]

    async def test_a_member_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_app(session_factory), bob, tenant_id) as client:
            response = await client.get("/organizations/current/issues")

        assert response.status_code == 403


class TestWhatTheCallerMayDo:
    @pytest.mark.parametrize(
        ("who", "administers", "can_manage_members"),
        [
            ("org-admin", True, True),
            ("member", False, False),
            # Only while the organization has no admin, to make one.
            ("operator-restoring", False, True),
            ("operator", False, False),
        ],
    )
    async def test_the_organization_says_whether_the_caller_runs_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        who: str,
        administers: bool,
        can_manage_members: bool,
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        restoring = who == "operator-restoring"
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "member" if restoring else "org_admin"),
                bob: ("member", "member"),
            },
        )
        caller = {"org-admin": ada, "member": bob}.get(who) or await _operator(
            session_factory
        )

        async with _client(_app(session_factory), caller, tenant_id) as client:
            response = await client.get("/organizations/current")

        assert response.status_code == 200, response.text
        assert (
            response.json()["administers"],
            response.json()["can_manage_members"],
        ) == (administers, can_manage_members)

    async def test_each_member_says_what_an_org_admin_may_do_with_them(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob, cy = _name("ada"), _name("bob"), _name("cy")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("admin", "org_admin"),
                bob: ("member", "member"),
                cy: ("member", "org_admin"),
            },
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            response = await client.get("/organizations/current/members")

        assert response.status_code == 200, response.text
        assert {
            row["user_id"]: (
                row["can_change_role"],
                row["can_grant_org_admin"],
                row["can_remove"],
            )
            for row in response.json()
        } == {
            # Their own row too: they step down or leave while another remains.
            ada: (True, True, True),
            bob: (True, True, True),
            cy: (True, True, True),
        }

    async def test_the_only_org_admins_row_says_why_it_cannot_change(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """As the workspace roster does for its last admin: the flags answer
        what the routes would, and the reason says what to do first."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory,
            {ada: ("admin", "org_admin"), bob: ("member", "member")},
        )

        async with _client(_app(session_factory), ada, tenant_id) as client:
            listed = await client.get("/organizations/current/members")
            demoted = await client.patch(
                f"/organizations/current/members/{ada}", json={"role": "member"}
            )

        assert listed.status_code == 200, listed.text
        rows = {row["user_id"]: row for row in listed.json()}
        assert (
            rows[ada]["can_change_role"],
            rows[ada]["change_role_blocked_reason"],
            rows[ada]["can_remove"],
            rows[ada]["remove_blocked_reason"],
        ) == (
            False,
            LAST_ORGANIZATION_ADMIN_REFUSAL,
            False,
            LAST_ORGANIZATION_ADMIN_REFUSAL,
        )
        assert (
            rows[bob]["can_change_role"],
            rows[bob]["change_role_blocked_reason"],
            rows[bob]["can_remove"],
        ) == (True, None, True)
        assert demoted.status_code == 409, demoted.text

    async def test_the_operator_restoring_an_admin_may_change_roles_and_nothing_more(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        bob = _name("bob")
        tenant_id = await _workspace(session_factory, {bob: ("member", "member")})
        operator_id = await _operator(session_factory)

        async with _client(_app(session_factory), operator_id, tenant_id) as client:
            response = await client.get("/organizations/current/members")

        assert response.status_code == 200, response.text
        [row] = response.json()
        assert (row["can_change_role"], row["can_remove"]) == (True, False)

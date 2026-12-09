"""The workspace rules of an organization whose members come from a
directory, against Postgres.

Such an organization has one open workspace with every member in it. Routes
that change its workspaces or their members give 409, to the operator too. Its
`org_admin` administers the workspace without a workspace admin row. An
organization with no link keeps every route.
"""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Organization,
    Tenant,
    TenantJoinDomain,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.join_domain_store import JoinDomainStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import (
    LINKED_ORGANIZATION_REFUSAL,
    create_jwt,
    open_workspaces_of,
)
from switch_core.gateway.organization_workspaces import ALREADY_OPEN
from switch_core.gateway.tenants import LAST_OPEN_WORKSPACE
from switch_core.organization_directory import LocalDirectory
from tests.switch_core.gateway.test_organization_routes import (
    _app,
    _client,
    _FakeClientLifecycle,
    _name,
    _operator,
)
from tests.switch_core.gateway.test_tenant_resolution import (
    _KEYRING as _SESSION_KEYRING,
)
from tests.switch_core.gateway.test_tenant_resolution import (
    _client as _session_client,
)
from tests.switch_core.gateway.test_tenant_resolution import _session_app
from tests.switch_core.gateway.test_workspace_archive_routes import (
    WORKSPACES,
    _Organization,
    _organization,
    _with_archive,
)

pytestmark = pytest.mark.asyncio


class _LinkedDirectory(LocalDirectory):
    """Switch's own tables, except that an organization with a WorkOS id
    takes its members from the directory, as in WorkOS mode."""

    def keeps_members_of(self, organization: Organization) -> bool:
        return organization.workos_organization_id is not None


class _Lifecycle(_FakeClientLifecycle):
    """Makes workspaces, as `_FakeClientLifecycle` does, and lets one go."""

    async def reconcile_tenant(self, tenant_id: str) -> None:
        pass

    def announce(self, tenant_id: str) -> None:
        pass


def _linked_app(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    one_organization_one_workspace: bool = False,
) -> FastAPI:
    app = _app(
        session_factory, one_organization_one_workspace=one_organization_one_workspace
    )
    _with_archive(app)
    app.dependency_overrides[gw_deps.get_organization_directory] = _LinkedDirectory
    app.dependency_overrides[gw_deps.get_join_domain_store] = JoinDomainStore
    app.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: _Lifecycle(
        session_factory
    )
    return app


async def _organization_of(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> str:
    async with tenant_session(session_factory, tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
    assert tenant is not None and tenant.organization_id is not None
    return tenant.organization_id


async def _link(
    session_factory: async_sessionmaker[AsyncSession], org: _Organization
) -> None:
    organization_id = await _organization_of(session_factory, org.first)
    async with session_factory() as session:
        await session.execute(
            update(Organization)
            .where(Organization.id == organization_id)
            .values(workos_organization_id=f"org_{organization_id}")
        )
        await session.commit()


async def _set_role(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    user_id: str,
    role: str,
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(TenantMember)
            .where(TenantMember.tenant_id == tenant_id, TenantMember.user_id == user_id)
            .values(role=role)
        )
        await session.commit()


async def _archive(
    session_factory: async_sessionmaker[AsyncSession], app: FastAPI, org: _Organization
) -> None:
    async with _client(app, org.ada, org.first) as client:
        archived = await client.post(f"{WORKSPACES}/{org.second}/archive")
    assert archived.status_code == 200, archived.text


async def _workspace_state(
    session_factory: async_sessionmaker[AsyncSession], org: _Organization
) -> tuple[str, bool, dict[str, str]]:
    async with tenant_session(session_factory, org.second) as session:
        tenant = await session.get(Tenant, org.second)
        assert tenant is not None
        roles = {
            member.user_id: member.role
            for member in await session.scalars(select(TenantMember))
        }
    return tenant.name, tenant.archived_at is not None, roles


def _organization_requests(org: _Organization) -> list[tuple[str, str, dict | None]]:
    workspace = f"{WORKSPACES}/{org.second}"
    return [
        ("POST", WORKSPACES, {"name": "Third"}),
        ("PATCH", workspace, {"name": "Renamed"}),
        ("PUT", f"{workspace}/admins", {"user_ids": [org.bob]}),
        ("POST", f"{workspace}/members", {"user_id": org.ada, "role": "admin"}),
        ("PATCH", f"{workspace}/members/{org.bob}", {"role": "admin"}),
        ("DELETE", f"{workspace}/members/{org.bob}", None),
        ("POST", f"{workspace}/invitations", {"role": "member"}),
        ("POST", f"{workspace}/archive", None),
    ]


def _workspace_requests(org: _Organization) -> list[tuple[str, str, dict | None]]:
    workspace = f"/tenants/{org.second}"
    return [
        ("PATCH", workspace, {"name": "Renamed"}),
        ("POST", f"{workspace}/invitations", {"role": "member"}),
        ("POST", f"{workspace}/join-domains", {"domain": "example.invalid"}),
        ("PATCH", f"{workspace}/members/{org.bob}", {"role": "admin"}),
        ("DELETE", f"{workspace}/members/{org.bob}", None),
    ]


class TestRefusals:
    async def test_an_org_admin_is_refused_each_change_and_nothing_changes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _link(session_factory, org)
        before = await _workspace_state(session_factory, org)

        async with _client(app, org.ada, org.first) as client:
            answers = [
                await client.request(method, path, json=body)
                for method, path, body in _organization_requests(org)
            ]

        assert [(a.status_code, a.json()["detail"]) for a in answers] == [
            (409, LINKED_ORGANIZATION_REFUSAL)
        ] * len(answers)
        assert await _workspace_state(session_factory, org) == before

    @pytest.mark.parametrize("who", ["carol", "operator"])
    async def test_the_workspaces_own_routes_are_refused_also_for_the_operator(
        self, session_factory: async_sessionmaker[AsyncSession], who: str
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _link(session_factory, org)
        caller = org.carol if who == "carol" else await _operator(session_factory)
        before = await _workspace_state(session_factory, org)

        async with _client(app, caller, org.second) as client:
            answers = [
                await client.request(method, path, json=body)
                for method, path, body in _workspace_requests(org)
            ]

        assert [(a.status_code, a.json()["detail"]) for a in answers] == [
            (409, LINKED_ORGANIZATION_REFUSAL)
        ] * len(answers)
        assert await _workspace_state(session_factory, org) == before

    async def test_adding_a_workspace_gives_the_linked_reason_under_one_workspace_per_organization(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        org = await _organization(session_factory, _linked_app(session_factory))
        await _link(session_factory, org)
        app = _linked_app(session_factory, one_organization_one_workspace=True)

        async with _client(app, org.ada, org.first) as client:
            added = await client.post(WORKSPACES, json={"name": "Third"})

        assert (added.status_code, added.json()["detail"]) == (
            409,
            LINKED_ORGANIZATION_REFUSAL,
        )

    async def test_an_organization_with_no_link_is_not_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)

        async with _client(app, org.ada, org.first) as client:
            renamed = await client.patch(
                f"{WORKSPACES}/{org.second}", json={"name": "Renamed"}
            )
            role = await client.patch(
                f"{WORKSPACES}/{org.second}/members/{org.bob}", json={"role": "admin"}
            )
        async with _client(app, org.carol, org.second) as client:
            invited = await client.post(
                f"/tenants/{org.second}/invitations", json={"role": "member"}
            )

        assert renamed.status_code == 200, renamed.text
        assert role.status_code == 200, role.text
        assert invited.status_code == 201, invited.text

    @pytest.mark.parametrize("linked", [True, False])
    async def test_the_member_list_offers_changes_only_with_no_link(
        self, session_factory: async_sessionmaker[AsyncSession], linked: bool
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        if linked:
            await _link(session_factory, org)

        async with _client(app, org.carol, org.second) as client:
            listed = await client.get(f"/tenants/{org.second}/members")

        assert listed.status_code == 200, listed.text
        bob = next(row for row in listed.json() if row["user_id"] == org.bob)
        assert (bob["can_change_role"], bob["can_remove"]) == (
            not linked,
            not linked,
        )


class TestWhatStaysPossible:
    async def test_an_old_invitation_is_revoked_and_a_join_domain_removed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        async with _client(app, org.carol, org.second) as client:
            invited = await client.post(
                f"/tenants/{org.second}/invitations", json={"role": "member"}
            )
        async with tenant_session(session_factory, org.second) as session:
            session.add(
                TenantJoinDomain(
                    tenant_id=org.second, domain="example.invalid", created_by=org.carol
                )
            )
            await session.commit()
        await _link(session_factory, org)

        async with _client(app, org.carol, org.second) as client:
            revoked = await client.delete(
                f"/tenants/{org.second}/invitations/{invited.json()['id']}"
            )
            removed = await client.delete(
                f"/tenants/{org.second}/join-domains/example.invalid"
            )

        assert revoked.status_code == 200, revoked.text
        assert removed.status_code == 204, removed.text


class TestInvitationMadeBeforeTheLink:
    async def test_the_preview_is_refused_as_accepting_it_is(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        async with _client(app, org.carol, org.second) as client:
            invited = await client.post(
                f"/tenants/{org.second}/invitations", json={"role": "member"}
            )
        await _link(session_factory, org)
        dave = _name("dave")
        async with session_factory() as session:
            session.add(
                User(
                    id=dave,
                    name=dave,
                    email=f"{dave}@example.invalid",
                    role="user",
                    email_verified_at=datetime.now(UTC),
                )
            )
            await session.commit()
        token = {"token": invited.json()["token"]}

        async with _client(app, dave, None) as client:
            previewed = await client.post("/invitations/preview", json=token)
            accepted = await client.post("/invitations/accept", json=token)

        assert (previewed.status_code, previewed.json()["detail"]) == (
            accepted.status_code,
            accepted.json()["detail"],
        )
        assert previewed.status_code == 409, previewed.text
        assert previewed.json()["detail"] == LINKED_ORGANIZATION_REFUSAL


class TestRestore:
    async def test_restore_is_refused_while_another_workspace_is_open(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _archive(session_factory, app, org)
        await _link(session_factory, org)

        async with _client(app, org.ada, org.first) as client:
            listed = await client.get(WORKSPACES)
            restored = await client.post(f"{WORKSPACES}/{org.second}/restore")

        second = next(row for row in listed.json() if row["id"] == org.second)
        assert second["can_restore"] is False
        assert restored.status_code == 409, restored.text
        assert restored.json()["detail"] == ALREADY_OPEN

    async def test_two_restored_at_once_leave_one_open(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """With none open, each restore sees the other's once it commits."""
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _archive(session_factory, app, org)
        async with tenant_session(session_factory, org.first) as session:
            first = await session.get(Tenant, org.first)
            assert first is not None
            first.archived_at = datetime.now(UTC)
            await session.commit()
        await _link(session_factory, org)

        async with (
            _client(app, org.ada, org.first) as one,
            _client(app, org.ada, org.first) as other,
        ):
            answers = await asyncio.gather(
                one.post(f"{WORKSPACES}/{org.first}/restore"),
                other.post(f"{WORKSPACES}/{org.second}/restore"),
            )

        assert sorted(answer.status_code for answer in answers) == [200, 409]
        organization_id = await _organization_of(session_factory, org.second)
        assert len(await open_workspaces_of(session_factory, organization_id)) == 1

    async def test_restoring_the_open_workspace_again_is_not_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _archive(session_factory, app, org)
        await _link(session_factory, org)

        async with _client(app, org.ada, org.first) as client:
            again = await client.post(f"{WORKSPACES}/{org.first}/restore")

        assert again.status_code == 200, again.text

    async def test_restore_is_offered_in_an_organization_with_no_link(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _archive(session_factory, app, org)

        async with _client(app, org.ada, org.first) as client:
            listed = await client.get(WORKSPACES)

        assert {row["id"]: row["can_restore"] for row in listed.json()}[org.second]


class TestDelete:
    async def test_an_org_admin_deletes_a_workspace_other_members_are_in(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _link(session_factory, org)
        await _set_role(session_factory, org.second, org.ada, "member")

        async with _client(app, org.ada, org.second) as client:
            current = await client.get("/tenants/current")
            deleted = await client.request(
                "DELETE", f"/tenants/{org.second}", json={"name": "Second"}
            )

        assert current.json()["can_delete"] is True
        assert deleted.status_code == 200, deleted.text
        async with session_factory() as session:
            assert await session.get(Tenant, org.second) is None

    async def test_the_last_open_workspace_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        await _archive(session_factory, app, org)
        await _link(session_factory, org)

        async with _client(app, org.ada, org.first) as client:
            current = await client.get("/tenants/current")
            refused = await client.request(
                "DELETE", f"/tenants/{org.first}", json={"name": "Acme"}
            )

        assert current.json()["can_delete"] is False
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == LAST_OPEN_WORKSPACE

    async def test_with_no_link_other_members_still_count(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)

        async with _client(app, org.ada, org.second) as client:
            refused = await client.request(
                "DELETE", f"/tenants/{org.second}", json={"name": "Second"}
            )

        assert refused.status_code == 409, refused.text
        assert "other users" in refused.json()["detail"]


class TestOrgAdminAdministers:
    @pytest.mark.parametrize(("linked", "status"), [(True, 200), (False, 403)])
    async def test_an_org_admin_with_no_admin_row_erases_and_sets_message_deletion(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        linked: bool,
        status: int,
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        if linked:
            await _link(session_factory, org)
        await _set_role(session_factory, org.second, org.ada, "member")

        async with _client(app, org.ada, org.second) as client:
            people = await client.get(f"/tenants/{org.second}/people")
            retention = await client.put(
                f"/tenants/{org.second}/retention", json={"message_retention_days": 30}
            )
            current = await client.get("/tenants/current")

        assert (people.status_code, retention.status_code) == (status, status)
        assert current.json()["can_manage_data_protection"] is linked

    @pytest.mark.parametrize("linked", [True, False])
    async def test_workspaces_with_no_admin_row_are_issues_only_with_no_link(
        self, session_factory: async_sessionmaker[AsyncSession], linked: bool
    ) -> None:
        app = _linked_app(session_factory)
        org = await _organization(session_factory, app)
        if linked:
            await _link(session_factory, org)
        # The superuser ignores row-level security, so an admin row anywhere counts.
        await _set_role(session_factory, org.first, org.ada, "member")
        await _set_role(session_factory, org.second, org.ada, "member")
        await _set_role(session_factory, org.second, org.carol, "member")

        async with _client(app, org.ada, org.first) as client:
            issues = await client.get("/organizations/current/issues")

        assert issues.status_code == 200, issues.text
        expected = [
            {
                "kind": "workspace_without_admin",
                "workspace_id": workspace_id,
                "workspace_name": name,
                "agents": [],
            }
            for workspace_id, name in ((org.first, "Acme"), (org.second, "Second"))
        ]
        assert issues.json() == ([] if linked else expected)


class TestSessionState:
    @pytest.mark.parametrize("linked", [True, False])
    async def test_an_org_admin_may_add_a_workspace_only_with_no_link(
        self, session_factory: async_sessionmaker[AsyncSession], linked: bool
    ) -> None:
        org = await _organization(session_factory, _linked_app(session_factory))
        if linked:
            await _link(session_factory, org)
        app = _session_app(
            session_factory, signup_mode="open", one_organization_one_workspace=False
        )
        app.dependency_overrides[gw_deps.get_organization_directory] = _LinkedDirectory

        token = create_jwt(
            org.ada,
            f"{org.ada}@example.invalid",
            "user",
            _SESSION_KEYRING,
            org.first,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _session_client(app, token) as client:
            state = await client.get("/auth/session")

        assert state.status_code == 200, state.text
        assert state.json()["can_add_workspace"] is not linked

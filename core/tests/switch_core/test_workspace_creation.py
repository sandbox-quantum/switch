"""The workspace of an organization linked to a directory, and its members'
memberships there, against Postgres on the restricted role row-level
security applies to; `owner` only arranges fixtures and reads results."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.audit import AuditAction, OrganizationAuditAction
from switch_core.db.models import (
    AuditEvent,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import workspace_creation
from switch_core.gateway.workspace_creation import ensure_default_workspace
from switch_core.organization_access import lock_organization_member
from switch_core.organization_mirror import ensure_workspace_memberships
from tests.conftest import RLSHarness
from tests.switch_core.gateway.test_organization_routes import _FakeClientLifecycle

pytestmark = pytest.mark.no_ambient_tenant


_LOCK_NOT_AVAILABLE = "55P03"


async def _add_is_blocked_by_lock(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    organization_id: str,
    user_id: str,
) -> bool:
    """Return whether adding `user_id` to `tenant_id` is blocked by a row lock.

    Runs `UserStore.add_organization_members` with a 1 ms `lock_timeout`.
    If another transaction holds a lock the add needs, Postgres raises
    "lock not available" at once and this returns True. Otherwise the add
    is rolled back and this returns False."""
    async with tenant_session(session_factory, tenant_id) as session:
        await session.execute(text("SET LOCAL lock_timeout = '1ms'"))
        try:
            await UserStore().add_organization_members(
                session,
                tenant_id=tenant_id,
                organization_id=organization_id,
                user_ids=[user_id],
            )
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
                raise
            return True
        await session.rollback()
    return False


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _as_service(lifecycle: _FakeClientLifecycle) -> ClientLifecycleService:
    return cast(ClientLifecycleService, lifecycle)


def _lifecycle(
    session_factory: async_sessionmaker[AsyncSession],
) -> ClientLifecycleService:
    return _as_service(_FakeClientLifecycle(session_factory))


async def _organization(owner, *, linked: bool = True) -> Organization:
    organization = Organization(
        id=_id("org"),
        slug=_id("acme"),
        name="Acme",
        workos_organization_id=_id("org_workos") if linked else None,
    )
    async with owner() as session:
        session.add(organization)
        await session.commit()
    return organization


async def _person(owner, organization_id: str | None, role: str = "member") -> str:
    user_id = _id("user")
    async with owner() as session:
        session.add(
            User(
                id=user_id,
                name=user_id,
                email=f"{user_id}@example.invalid",
                role="user",
            )
        )
        await session.flush()
        if organization_id is not None:
            session.add(
                OrganizationMember(
                    organization_id=organization_id, user_id=user_id, role=role
                )
            )
        await session.commit()
    return user_id


async def _workspace(owner, organization_id: str, *, archived: bool = False) -> str:
    tenant_id = str(uuid.uuid4())
    async with owner() as session:
        session.add(
            Tenant(
                id=tenant_id,
                name="Existing",
                slug=_id("existing"),
                organization_id=organization_id,
                archived_at=datetime.now(UTC) if archived else None,
            )
        )
        await session.commit()
    return tenant_id


async def _workspaces(owner, organization_id: str) -> list[Tenant]:
    async with owner() as session:
        return list(
            await session.scalars(
                select(Tenant).where(Tenant.organization_id == organization_id)
            )
        )


async def _memberships(owner, tenant_id: str) -> dict[str, str]:
    async with owner() as session:
        rows = await session.execute(
            select(TenantMember.user_id, TenantMember.role).where(
                TenantMember.tenant_id == tenant_id
            )
        )
        return {user_id: role for user_id, role in rows}


class TestTheDefaultWorkspace:
    async def test_a_linked_organization_with_none_gets_default_with_its_members(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        admin = await _person(owner, organization.id, "org_admin")
        viewer = await _person(owner, organization.id)
        outsider = await _person(owner, None)

        made = await ensure_default_workspace(
            restricted,
            _lifecycle(restricted),
            UserStore(),
            organization.id,
            source="sign_in",
            wait_for_lock=False,
            actor_id=None,
        )

        assert made is not None
        [workspace] = await _workspaces(owner, organization.id)
        assert workspace.id == made.id
        assert workspace.name == "Default"
        assert workspace.slug == f"{organization.slug}-default"
        # Nobody holds an admin row: the Org Admins administer it.
        assert await _memberships(owner, workspace.id) == {
            admin: "member",
            viewer: "member",
        }
        assert outsider not in await _memberships(owner, workspace.id)

    async def test_it_spends_nobodys_allowance_and_is_recorded_as_the_systems(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        viewer = await _person(owner, organization.id)

        made = await ensure_default_workspace(
            restricted,
            _lifecycle(restricted),
            UserStore(),
            organization.id,
            source="sign_in",
            wait_for_lock=False,
            actor_id=None,
        )

        assert made is not None
        async with owner() as session:
            person = await session.get(User, viewer)
            [created] = await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == organization.id,
                    OrganizationAuditEvent.action
                    == OrganizationAuditAction.WORKSPACE_CREATED,
                )
            )
        assert person is not None and person.workspaces_created == 0
        assert created.actor_user_id is None
        assert created.target_id == made.id
        assert created.details is not None
        assert created.details["source"] == "sign_in"

    @pytest.mark.parametrize("archived", [False, True])
    async def test_an_organization_with_a_workspace_gets_none(
        self, rls_harness: RLSHarness, archived: bool
    ) -> None:
        """An archived one counts: an Org Admin can restore it."""
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        existing = await _workspace(owner, organization.id, archived=archived)
        lifecycle = _FakeClientLifecycle(restricted)

        made = await ensure_default_workspace(
            restricted,
            _as_service(lifecycle),
            UserStore(),
            organization.id,
            source="sign_in",
            wait_for_lock=False,
            actor_id=None,
        )

        assert made is None
        assert [t.id for t in await _workspaces(owner, organization.id)] == [existing]

    async def test_an_organization_with_no_link_gets_none(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner, linked=False)
        await _person(owner, organization.id)
        lifecycle = _FakeClientLifecycle(restricted)

        made = await ensure_default_workspace(
            restricted,
            _as_service(lifecycle),
            UserStore(),
            organization.id,
            source="sign_in",
            wait_for_lock=False,
            actor_id=None,
        )

        assert made is None
        assert await _workspaces(owner, organization.id) == []

    async def test_a_taken_slug_gets_a_suffix(self, rls_harness: RLSHarness) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        other = await _organization(owner)
        async with owner() as session:
            session.add(
                Tenant(
                    id=str(uuid.uuid4()),
                    name="Taken",
                    slug=f"{organization.slug}-default",
                    organization_id=other.id,
                )
            )
            await session.commit()

        made = await ensure_default_workspace(
            restricted,
            _lifecycle(restricted),
            UserStore(),
            organization.id,
            source="sign_in",
            wait_for_lock=False,
            actor_id=None,
        )

        assert made is not None
        assert made.slug.startswith(f"{organization.slug}-default-")

    async def test_two_at_once_make_one(self, rls_harness: RLSHarness) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        first = await _person(owner, organization.id)
        second = await _person(owner, organization.id)
        lifecycle = _FakeClientLifecycle(restricted)

        results = await asyncio.gather(
            ensure_default_workspace(
                restricted,
                _as_service(lifecycle),
                UserStore(),
                organization.id,
                source="sign_in",
                wait_for_lock=False,
                actor_id=None,
            ),
            ensure_default_workspace(
                restricted,
                _as_service(lifecycle),
                UserStore(),
                organization.id,
                source="sign_in",
                wait_for_lock=False,
                actor_id=None,
            ),
        )

        assert sum(result is not None for result in results) == 1
        [workspace] = await _workspaces(owner, organization.id)
        assert await _memberships(owner, workspace.id) == {
            first: "member",
            second: "member",
        }

    # A regression waits for ever on the lock this test holds.
    @pytest.mark.timeout(10)
    async def test_a_held_lock_is_not_waited_for(self, rls_harness: RLSHarness) -> None:
        """A second sign-in moves on instead of waiting for the first one to
        make the workspace. Waiting sign-ins would hold pooled connections."""
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        await _person(owner, organization.id)

        async with owner() as making:
            await making.execute(
                select(Organization)
                .where(Organization.id == organization.id)
                .with_for_update(read=False, key_share=True)
            )
            made = await ensure_default_workspace(
                restricted,
                _lifecycle(restricted),
                UserStore(),
                organization.id,
                source="sign_in",
                wait_for_lock=False,
                actor_id=None,
            )
            await making.rollback()

        assert made is None
        assert await _workspaces(owner, organization.id) == []

    async def test_creating_the_organization_waits_and_makes_no_second(
        self, rls_harness: RLSHarness
    ) -> None:
        """Creating the organization waits for a sign-in making its Default,
        then finds it and makes none."""
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        await _person(owner, organization.id)

        async with owner() as signing_in:
            await signing_in.execute(
                select(Organization)
                .where(Organization.id == organization.id)
                .with_for_update(read=False, key_share=True)
            )
            creating = asyncio.create_task(
                ensure_default_workspace(
                    restricted,
                    _lifecycle(restricted),
                    UserStore(),
                    organization.id,
                    source="organization_created",
                    wait_for_lock=True,
                    actor_id=None,
                )
            )
            await asyncio.sleep(0.2)
            waited = not creating.done()
            await _workspace(owner, organization.id)
            await signing_in.commit()
        made = await creating

        assert waited
        assert made is None
        assert len(await _workspaces(owner, organization.id)) == 1

    @pytest.mark.parametrize(
        ("wait_for_lock", "expected_clause"),
        [
            (False, "FOR NO KEY UPDATE SKIP LOCKED"),
            (True, "FOR NO KEY UPDATE"),
        ],
    )
    async def test_default_workspace_locks_organization_with_for_no_key_update(
        self,
        monkeypatch: pytest.MonkeyPatch,
        wait_for_lock: bool,
        expected_clause: str,
    ) -> None:
        captured_statements: list[Any] = []

        class _FakeSession:
            async def scalar(self, statement: Any) -> Organization | None:
                captured_statements.append(statement)
                return None

        @asynccontextmanager
        async def _fake_organization_session(_factory: Any, _organization_id: str):
            yield _FakeSession()

        async def _no_tenants(_factory: Any, _organization_id: str) -> list[str]:
            return []

        monkeypatch.setattr(workspace_creation, "tenants_of_organization", _no_tenants)
        monkeypatch.setattr(
            workspace_creation,
            "organization_session",
            _fake_organization_session,
        )

        made = await ensure_default_workspace(
            cast(async_sessionmaker[AsyncSession], object()),
            cast(ClientLifecycleService, object()),
            UserStore(),
            "org-123",
            source="sign_in",
            wait_for_lock=wait_for_lock,
            actor_id=None,
        )

        assert made is None
        assert len(captured_statements) == 1
        stmt = captured_statements[0]
        assert stmt._for_update_arg is not None
        assert stmt._for_update_arg.read is False
        assert stmt._for_update_arg.key_share is True
        assert stmt._for_update_arg.skip_locked is (not wait_for_lock)
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert sql.endswith(expected_clause)
        assert "FOR KEY SHARE" not in sql


class TestWorkspaceMemberships:
    async def test_org_members_get_a_member_row_in_each_open_workspace(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        open_one = await _workspace(owner, organization.id)
        archived = await _workspace(owner, organization.id, archived=True)
        ada = await _person(owner, organization.id)

        await ensure_workspace_memberships(
            restricted,
            UserStore(),
            organization.id,
            user_ids=[ada],
            source="daily_check",
        )

        assert await _memberships(owner, open_one) == {ada: "member"}
        assert await _memberships(owner, archived) == {}
        async with owner() as session:
            [added] = await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == organization.id,
                    OrganizationAuditEvent.action
                    == OrganizationAuditAction.MEMBER_ADDED_TO_WORKSPACE,
                )
            )
            [in_workspace] = await session.scalars(
                select(AuditEvent).where(
                    AuditEvent.tenant_id == open_one,
                    AuditEvent.action == AuditAction.MEMBER_ADDED_BY_ORGANIZATION,
                )
            )
        assert added.actor_user_id is None
        assert added.target_id == ada
        assert added.details is not None
        assert added.details["source"] == "daily_check"
        assert in_workspace.actor_user_id is None
        assert in_workspace.target_id == ada
        assert in_workspace.details == {"source": "daily_check", "role": "member"}

    async def test_an_existing_row_keeps_its_role(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        workspace = await _workspace(owner, organization.id)
        ada = await _person(owner, organization.id)
        async with owner() as session:
            session.add(TenantMember(tenant_id=workspace, user_id=ada, role="admin"))
            await session.commit()

        await ensure_workspace_memberships(
            restricted, UserStore(), organization.id, user_ids=[ada], source="sign_in"
        )

        assert await _memberships(owner, workspace) == {ada: "admin"}

    async def test_someone_not_in_the_organization_gets_none(
        self, rls_harness: RLSHarness
    ) -> None:
        """A removal that commits first is not undone."""
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        workspace = await _workspace(owner, organization.id)
        removed = await _person(owner, None)

        await ensure_workspace_memberships(
            restricted,
            UserStore(),
            organization.id,
            user_ids=[removed],
            source="sign_in",
        )

        assert await _memberships(owner, workspace) == {}

    async def test_a_removal_under_way_holds_off_the_add(
        self, rls_harness: RLSHarness
    ) -> None:
        """A removal locks the person's organization row
        (`lock_organization_member`), which blocks the add until the removal
        commits. After that the add finds no member, and adds nothing. The
        removal route itself is driven the same way in
        `test_organization_directory_routes` (`_SignInWhileRemoving`)."""
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization = await _organization(owner)
        workspace = await _workspace(owner, organization.id)
        ada = await _person(owner, organization.id)

        async with owner() as removal:
            member = await lock_organization_member(removal, organization.id, ada)
            assert member is not None
            blocked = await _add_is_blocked_by_lock(
                restricted, workspace, organization.id, ada
            )
            await removal.delete(member)
            await removal.commit()

        assert blocked
        await ensure_workspace_memberships(
            restricted,
            UserStore(),
            organization.id,
            user_ids=[ada],
            source="sign_in",
        )
        assert await _memberships(owner, workspace) == {}

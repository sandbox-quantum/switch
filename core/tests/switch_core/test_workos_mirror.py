"""The WorkOS mirror: events and the daily check applied to linked
organizations, against Postgres on the restricted role and a stand-in for
WorkOS; `owner` only arranges fixtures and reads results."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text

from switch_core import workos_mirror
from switch_core.db.audit import OrganizationAuditAction
from switch_core.db.models import (
    DirectoryEventCursor,
    OidcIdentity,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    OwnershipLease,
    ServerAuditEvent,
    SwitchCoreProcess,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.ownership_lease_store import OwnershipLeaseStore
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.organization_directory import DirectoryUnavailable
from switch_core.ownership import Fence
from switch_core.workos_directory import EventCursorRejected
from switch_core.workos_mirror import (
    EVENT_TYPES,
    MAX_EVENT_ATTEMPTS,
    MIRROR_KEY,
    MIRROR_KIND,
    TakenOver,
    WorkOSMirror,
)
from tests.conftest import RLSHarness
from tests.switch_core.test_organization_mirror_apply import _dependencies

pytestmark = pytest.mark.no_ambient_tenant

ISSUER = "https://auth.example.test"


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


class _WorkOS:
    """Memberships by (WorkOS user, WorkOS organization) -> Switch role,
    organizations by id (each "Acme" with no `external_id` until changed),
    and the events that changed them, served a page of `page` at a time."""

    def __init__(self, page: int = 100) -> None:
        self.memberships: dict[tuple[str, str], str] = {}
        self.organizations: dict[str, dict[str, Any]] = {}
        self.organizations_read: list[str] = []
        self.log: list[dict[str, Any]] = []
        self.page = page
        self.asked: list[dict[str, Any]] = []
        self.fail_role_for: str | None = None
        self.reject_cursor = False
        self.fail_events = False
        self.fail_members = False

    def change(self, subject: str, organization: str, role: str | None) -> None:
        if role is None:
            self.memberships.pop((subject, organization), None)
            kind = "deleted"
        else:
            kind = (
                "created"
                if (subject, organization) not in self.memberships
                else "updated"
            )
            self.memberships[(subject, organization)] = role
        self.log.append(
            {
                "id": f"event_{len(self.log):04d}",
                "event": f"organization_membership.{kind}",
                "data": {"user_id": subject, "organization_id": organization},
            }
        )

    async def events(
        self, types: tuple[str, ...], *, after: str | None, range_start: datetime
    ) -> list[dict[str, Any]]:
        assert types == EVENT_TYPES
        self.asked.append({"after": after, "range_start": range_start})
        if self.fail_events:
            raise DirectoryUnavailable("WorkOS answered 503 for /events.")
        if self.reject_cursor:
            raise EventCursorRejected("WorkOS answered 400 for /events.")
        start = 0
        if after is not None:
            start = next(i for i, e in enumerate(self.log) if e.get("id") == after) + 1
        return self.log[start : start + self.page]

    def update_organization(self, organization: str, **fields: Any) -> None:
        """Change the organization and log its `organization.updated` event,
        with the new organization under `data`."""
        self.organizations[organization] = {
            **self.organizations.get(organization, {"name": "Acme"}),
            **fields,
        }
        self.log.append(
            {
                "id": f"event_{len(self.log):04d}",
                "event": "organization.updated",
                "data": {
                    "object": "organization",
                    "domains": [],
                    "metadata": {},
                    "external_id": None,
                    **self.organizations[organization],
                    "id": organization,
                },
                "context": {},
            }
        )

    async def organization(self, organization: str) -> dict[str, Any]:
        self.organizations_read.append(organization)
        return {
            "id": organization,
            "name": "Acme",
            "external_id": None,
            **self.organizations.get(organization, {}),
        }

    async def membership_role(self, subject: str, organization: str) -> str | None:
        if subject == self.fail_role_for:
            raise DirectoryUnavailable("WorkOS answered 500.")
        return self.memberships.get((subject, organization))

    async def organization_members(self, organization: str) -> dict[str, str]:
        if self.fail_members:
            raise DirectoryUnavailable("WorkOS answered 500.")
        return {
            subject: role
            for (subject, org), role in self.memberships.items()
            if org == organization
        }


async def _linked(owner, customer_id: str | None = None) -> tuple[str, str]:
    organization_id, workos_id = _id("org"), _id("org_workos")
    async with owner() as session:
        session.add(
            Organization(
                id=organization_id,
                slug=organization_id,
                name="Acme",
                workos_organization_id=workos_id,
                customer_id=customer_id,
            )
        )
        await session.commit()
    return organization_id, workos_id


async def _person(owner, subject: str | None) -> str:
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
        if subject is not None:
            session.add(OidcIdentity(user_id=user_id, iss=ISSUER, sub=subject))
        await session.commit()
    return user_id


async def _member(owner, organization_id: str, user_id: str, role: str) -> None:
    async with owner() as session:
        session.add(
            OrganizationMember(
                organization_id=organization_id, user_id=user_id, role=role
            )
        )
        await session.commit()


async def _roles(owner, organization_id: str) -> dict[str, str]:
    async with owner() as session:
        rows = await session.execute(
            select(OrganizationMember.user_id, OrganizationMember.role).where(
                OrganizationMember.organization_id == organization_id
            )
        )
        return {user_id: role for user_id, role in rows}


async def _workspace(owner, organization_id: str) -> str:
    tenant_id = str(uuid.uuid4())
    async with owner() as session:
        session.add(
            Tenant(
                id=tenant_id,
                name="Default",
                slug=_id("default"),
                organization_id=organization_id,
            )
        )
        await session.commit()
    return tenant_id


async def _workspace_members(owner, tenant_id: str) -> dict[str, str]:
    async with owner() as session:
        rows = await session.execute(
            select(TenantMember.user_id, TenantMember.role).where(
                TenantMember.tenant_id == tenant_id
            )
        )
        return {user_id: role for user_id, role in rows}


@pytest.fixture
def registry() -> Iterator[MetricsRegistry]:
    registry = MetricsRegistry()
    install(registry)
    try:
        yield registry
    finally:
        uninstall()


def _deletions_counted(registry: MetricsRegistry) -> float:
    return sum(
        number.value
        for payload in registry.collect()
        if payload.name == "switch.workos.organization_deleted"
        for number in payload.numbers
    )


def _delete_organization(workos: _WorkOS, workos_id: str) -> None:
    workos.log.append(
        {
            "id": f"event_{len(workos.log):04d}",
            "event": "organization.deleted",
            "data": {"id": workos_id},
        }
    )


class _Running:
    """A mirror and the fence it holds, as `ownership.py` would start it."""

    def __init__(self, mirror: WorkOSMirror, fence: Fence) -> None:
        self.mirror = mirror
        self.fence = fence

    async def poll_once(self) -> int:
        return await self.mirror.poll_once(self.fence)

    async def check_once(self) -> None:
        await self.mirror.check_once(self.fence)


async def _mirror(
    rls_harness: RLSHarness,
    workos: _WorkOS,
    clock: Callable[[], float] = lambda: 0.0,
) -> _Running:
    process_id = _id("process")
    async with rls_harness.owner() as session:
        session.add(SwitchCoreProcess(id=process_id))
        await session.flush()
        session.add(
            OwnershipLease(
                kind=MIRROR_KIND, key=MIRROR_KEY, process_id=process_id, token=1
            )
        )
        await session.commit()
    mirror = WorkOSMirror(
        rls_harness.restricted,
        workos,  # type: ignore[arg-type]
        _dependencies(rls_harness.restricted),
        OwnershipLeaseStore(),
        ISSUER,
        clock,
    )
    return _Running(
        mirror,
        Fence(
            kind=MIRROR_KIND,
            key=MIRROR_KEY,
            process_id=process_id,
            token=1,
            unheld_since=None,
        ),
    )


class TestEvents:
    async def test_the_first_poll_starts_from_now_and_later_ones_from_the_cursor(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        workos = _WorkOS(page=1)
        mirror = await _mirror(rls_harness, workos)

        assert await mirror.poll_once() == 0
        workos.change("user_ADA", workos_id, "member")
        workos.change("user_ADA", workos_id, "org_admin")
        assert await mirror.poll_once() == 2

        assert await _roles(owner, organization_id) == {ada: "org_admin"}
        assert workos.asked[0]["after"] is None
        assert workos.asked[-1]["after"] == "event_0001"
        async with owner() as session:
            cursor = await session.get(DirectoryEventCursor, "workos")
        assert cursor is not None and cursor.after == "event_0001"
        assert await mirror.poll_once() == 0

    async def test_an_event_reads_the_membership_as_it_is_now(
        self, rls_harness: RLSHarness
    ) -> None:
        """Read after the membership has gone, a `created` event removes
        nothing and adds nothing."""
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", workos_id, "member")
        workos.change("user_ADA", workos_id, None)

        await mirror.poll_once()

        assert await _roles(owner, organization_id) == {}

    async def test_a_removal_is_applied(self, rls_harness: RLSHarness) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        bea = await _person(owner, "user_BEA")
        await _member(owner, organization_id, ada, "member")
        await _member(owner, organization_id, bea, "org_admin")
        workos = _WorkOS()
        workos.memberships[("user_ADA", workos_id)] = "member"
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", workos_id, None)

        await mirror.poll_once()

        assert await _roles(owner, organization_id) == {bea: "org_admin"}

    async def test_events_for_other_organizations_and_strangers_are_skipped(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", _id("org_elsewhere"), "org_admin")
        workos.change("user_NOBODY", workos_id, "org_admin")

        assert await mirror.poll_once() == 2

        assert await _roles(owner, organization_id) == {}

    async def test_an_event_that_fails_is_read_again_next_time(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", workos_id, "member")
        workos.fail_role_for = "user_ADA"

        with pytest.raises(DirectoryUnavailable):
            await mirror.poll_once()
        workos.fail_role_for = None
        assert await mirror.poll_once() == 1

        assert await _roles(owner, organization_id) == {ada: "member"}

    async def test_a_deleted_organization_removes_nobody_and_is_reported(
        self, rls_harness: RLSHarness, registry: MetricsRegistry
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        await _member(owner, organization_id, ada, "org_admin")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        _delete_organization(workos, workos_id)

        await mirror.poll_once()

        assert await _roles(owner, organization_id) == {ada: "org_admin"}
        assert _deletions_counted(registry) == 1
        async with owner() as session:
            assert (
                await session.scalar(
                    select(Organization.workos_organization_id).where(
                        Organization.id == organization_id
                    )
                )
                == workos_id
            )
        async with owner() as session:
            [event] = await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == organization_id
                )
            )
        assert event.action == OrganizationAuditAction.DIRECTORY_CONFLICT
        assert event.details == {
            "source": "directory_event",
            "kind": "directory_organization_deleted",
            "workos_organization_id": workos_id,
        }


class TestDeletedOrganization:
    """An organization whose WorkOS organization was deleted is no longer
    followed: nothing is left there to check it against."""

    async def test_it_leaves_the_recheck_and_the_full_check(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        workos.fail_members = True
        mirror = await _mirror(rls_harness, workos)
        await mirror.check_once()
        assert mirror.mirror._recheck.keys() == {organization_id}
        _delete_organization(workos, workos_id)

        await mirror.poll_once()
        assert mirror.mirror._recheck == {}
        await mirror.check_once()
        await mirror.poll_once()

        assert mirror.mirror._recheck == {}

    async def test_a_restarted_mirror_does_not_follow_it_either(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        first = await _mirror(rls_harness, workos)
        await first.poll_once()
        _delete_organization(workos, workos_id)
        await first.poll_once()

        workos.fail_members = True
        second = WorkOSMirror(
            rls_harness.restricted,
            workos,  # type: ignore[arg-type]
            _dependencies(rls_harness.restricted),
            OwnershipLeaseStore(),
            ISSUER,
        )
        await second.check_once(first.fence)

        assert second._recheck == {}


class TestTheWorkspace:
    """Each member of a linked organization is a member of its workspace."""

    async def test_a_member_an_event_adds_gets_the_workspace(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workspace = await _workspace(owner, organization_id)
        ada = await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", workos_id, "member")

        await mirror.poll_once()

        assert await _workspace_members(owner, workspace) == {ada: "member"}

    async def test_the_daily_check_gives_each_member_what_they_lack(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workspace = await _workspace(owner, organization_id)
        ada = await _person(owner, "user_ADA")
        bea = await _person(owner, "user_BEA")
        await _member(owner, organization_id, ada, "member")
        await _member(owner, organization_id, bea, "org_admin")
        async with owner() as session:
            session.add(TenantMember(tenant_id=workspace, user_id=bea, role="admin"))
            await session.commit()
        workos = _WorkOS()
        workos.memberships = {
            ("user_ADA", workos_id): "member",
            ("user_BEA", workos_id): "org_admin",
        }

        await (await _mirror(rls_harness, workos)).check_once()

        assert await _workspace_members(owner, workspace) == {
            ada: "member",
            bea: "admin",
        }

    async def test_a_daily_check_that_cannot_add_members_is_counted(
        self,
        rls_harness: RLSHarness,
        registry: MetricsRegistry,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        await _workspace(owner, organization_id)

        async def failing(*args: object, **kwargs: object) -> None:
            raise RuntimeError("the workspaces could not be read")

        monkeypatch.setattr(workos_mirror, "ensure_workspace_memberships", failing)

        await (await _mirror(rls_harness, _WorkOS())).check_once()

        assert [
            (dict(number.attributes), number.value)
            for payload in registry.collect()
            if payload.name == "switch.workos.workspace_setup_failed"
            for number in payload.numbers
        ] == [({"stage": "daily_check"}, 1)]

    async def test_a_member_the_check_removes_gets_no_workspace_row(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, _ = await _linked(owner)
        workspace = await _workspace(owner, organization_id)
        ada = await _person(owner, "user_ADA")
        await _member(owner, organization_id, ada, "member")

        await (await _mirror(rls_harness, _WorkOS())).check_once()

        assert await _roles(owner, organization_id) == {}
        assert await _workspace_members(owner, workspace) == {}


class TestDailyCheck:
    async def test_brings_every_linked_organization_in_line(
        self, rls_harness: RLSHarness, caplog: pytest.LogCaptureFixture
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")  # listed, not in Switch
        bea = await _person(owner, "user_BEA")  # in Switch, no longer listed
        cy = await _person(owner, "user_CY")  # org_admin in Switch, member there
        dee = await _person(owner, None)  # in Switch, no WorkOS identity
        eve = await _person(owner, "user_EVE")  # stays org_admin
        for user_id, role in (
            (bea, "member"),
            (cy, "org_admin"),
            (dee, "member"),
            (eve, "org_admin"),
        ):
            await _member(owner, organization_id, user_id, role)
        workos = _WorkOS()
        workos.memberships = {
            ("user_ADA", workos_id): "member",
            ("user_CY", workos_id): "member",
            ("user_EVE", workos_id): "org_admin",
            ("user_STRANGER", workos_id): "member",
        }

        await (await _mirror(rls_harness, workos)).check_once()

        assert await _roles(owner, organization_id) == {
            ada: "member",
            cy: "member",
            dee: "member",
            eve: "org_admin",
        }
        assert f"User {dee} is in organization" in caplog.text


async def _organization(owner, organization_id: str) -> Organization:
    async with owner() as session:
        organization: Organization | None = await session.get(
            Organization, organization_id
        )
        assert organization is not None
        return organization


async def _audited(owner, organization_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with owner() as session:
        events = await session.scalars(
            select(OrganizationAuditEvent)
            .where(OrganizationAuditEvent.organization_id == organization_id)
            .order_by(OrganizationAuditEvent.occurred_at)
        )
        return [(event.action, event.details or {}) for event in events]


class TestName:
    """Switch copies a linked organization's name from WorkOS on
    `organization.updated` and in the daily check."""

    async def test_a_rename_in_workos_is_taken_and_audited(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.update_organization(workos_id, name="Acme Labs")

        await mirror.poll_once()

        organization = await _organization(owner, organization_id)
        assert (organization.name, organization.slug) == ("Acme Labs", organization_id)
        assert await _audited(owner, organization_id) == [
            (
                OrganizationAuditAction.ORGANIZATION_RENAMED,
                {
                    "name": "Acme Labs",
                    "previous_name": "Acme",
                    "source": "directory_event",
                },
            )
        ]

    async def test_the_daily_check_takes_it(self, rls_harness: RLSHarness) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        workos.organizations[workos_id] = {"name": "Acme Labs"}

        await (await _mirror(rls_harness, workos)).check_once()

        assert (await _organization(owner, organization_id)).name == "Acme Labs"
        [(action, details)] = await _audited(owner, organization_id)
        assert (action, details["source"]) == (
            OrganizationAuditAction.ORGANIZATION_RENAMED,
            "daily_check",
        )

    async def test_the_same_name_records_nothing(self, rls_harness: RLSHarness) -> None:
        owner = rls_harness.owner
        organization_id, _ = await _linked(owner)

        await (await _mirror(rls_harness, _WorkOS())).check_once()

        assert await _audited(owner, organization_id) == []

    async def test_an_update_that_leaves_the_name_alone_records_nothing(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.update_organization(workos_id, metadata={"active_workspace_id": "w1"})

        await mirror.poll_once()

        assert workos.organizations_read == [workos_id]
        assert (await _organization(owner, organization_id)).name == "Acme"
        assert await _audited(owner, organization_id) == []

    async def test_an_event_for_an_organization_nobody_linked_does_nothing(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, _ = await _linked(owner)
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.update_organization("org_workos-not-linked", name="Elsewhere")

        await mirror.poll_once()

        assert workos.organizations_read == []
        assert (await _organization(owner, organization_id)).name == "Acme"

    async def test_another_customer_is_reported_once_and_its_name_not_taken(
        self, rls_harness: RLSHarness, caplog: pytest.LogCaptureFixture
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner, customer_id="TENANT-1")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.update_organization(
            workos_id, name="Someone Else", external_id="tenant-2"
        )

        await mirror.poll_once()
        await mirror.check_once()

        organization = await _organization(owner, organization_id)
        assert (organization.name, organization.workos_organization_id) == (
            "Acme",
            workos_id,
        )
        assert organization.customer_id == "TENANT-1"
        assert await _audited(owner, organization_id) == [
            (
                OrganizationAuditAction.DIRECTORY_CONFLICT,
                {
                    "source": "directory_event",
                    "kind": "directory_customer_changed",
                    "workos_organization_id": workos_id,
                    "external_id": "tenant-2",
                },
            )
        ]
        assert caplog.text.count("names another customer") == 2

    async def test_the_same_customer_in_another_case_is_no_conflict(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner, customer_id="TENANT-1")
        workos = _WorkOS()
        workos.organizations[workos_id] = {
            "name": "Acme Labs",
            "external_id": "tenant-1",
        }

        await (await _mirror(rls_harness, workos)).check_once()

        assert (await _organization(owner, organization_id)).name == "Acme Labs"

    async def test_a_name_switch_would_refuse_is_not_taken(
        self, rls_harness: RLSHarness, caplog: pytest.LogCaptureFixture
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        workos.organizations[workos_id] = {"name": "Acme\u202ename"}

        await (await _mirror(rls_harness, workos)).check_once()

        assert (await _organization(owner, organization_id)).name == "Acme"
        assert await _audited(owner, organization_id) == []
        assert any(
            r.levelname == "ERROR" and "a name Switch refuses" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.timeout(10)
    async def test_committed_renames_are_not_audited_twice(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        workos.organizations[workos_id] = {"name": "Acme Labs"}
        mirror = await _mirror(rls_harness, workos)

        # Holds the row as the rename route does between its lock and its commit.
        async with owner() as renaming:
            organization = await renaming.get(
                Organization, organization_id, with_for_update={"key_share": True}
            )
            assert organization is not None
            organization.name = "Acme Labs"
            await renaming.flush()
            checking = asyncio.create_task(mirror.check_once())
            await _until_a_statement_waits_on_a_lock(owner, checking)
            await renaming.commit()
        await checking

        assert (await _organization(owner, organization_id)).name == "Acme Labs"
        assert await _audited(owner, organization_id) == []

    async def test_each_event_takes_the_name_workos_has_now(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.update_organization(workos_id, name="Acme Labs")
        workos.update_organization(workos_id, name="Acme Corp")

        await mirror.poll_once()

        assert (await _organization(owner, organization_id)).name == "Acme Corp"
        assert await _audited(owner, organization_id) == [
            (
                OrganizationAuditAction.ORGANIZATION_RENAMED,
                {
                    "name": "Acme Corp",
                    "previous_name": "Acme",
                    "source": "directory_event",
                },
            )
        ]


async def _until_a_statement_waits_on_a_lock(owner, task: asyncio.Task[None]) -> None:
    """Return once a statement in this database waits on a lock, or once
    `task` ends. The test's timeout bounds the wait."""
    while not task.done():
        async with owner() as session:
            waiting = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        if waiting:
            return


class TestRecovering:
    async def test_an_event_failing_every_time_is_passed_over_and_its_organization_rechecked(
        self, rls_harness: RLSHarness, caplog: pytest.LogCaptureFixture
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        bea = await _person(owner, "user_BEA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", workos_id, "member")
        workos.change("user_BEA", workos_id, "member")
        workos.fail_role_for = "user_ADA"

        for _ in range(MAX_EVENT_ATTEMPTS - 1):
            with pytest.raises(DirectoryUnavailable):
                await mirror.poll_once()
        assert await mirror.poll_once() == 2

        assert await _roles(owner, organization_id) == {bea: "member"}
        assert "failed 5 times; passed over" in caplog.text
        workos.fail_role_for = None
        await mirror.poll_once()
        assert await _roles(owner, organization_id) == {ada: "member", bea: "member"}

    async def test_an_event_switch_cannot_read_is_passed_over(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.log.append({"event": "organization_membership.created"})
        workos.log.append(
            {"id": "event_bad", "event": "organization_membership.updated"}
        )
        workos.change("user_ADA", workos_id, "member")

        await mirror.poll_once()

        assert await _roles(owner, organization_id) == {ada: "member"}

    async def test_a_page_with_no_event_to_move_past_is_left_to_the_next_pass(
        self, rls_harness: RLSHarness
    ) -> None:
        """Asking again from the same place would get the same page back, and
        again: the pass ends instead of spinning on it."""
        owner = rls_harness.owner
        _, workos_id = await _linked(owner)
        await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", workos_id, "member")
        await mirror.poll_once()
        workos.log.append({"event": "organization_membership.updated"})
        asked = len(workos.asked)

        assert await mirror.poll_once() == 0

        assert len(workos.asked) == asked + 1

    async def test_an_organization_linked_since_the_last_pass_is_checked_in_full(
        self, rls_harness: RLSHarness
    ) -> None:
        """An operator links it from another process, with no event to say
        so: its members don't wait for the daily check."""
        owner = rls_harness.owner
        ada = await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        organization_id, workos_id = await _linked(owner)
        workos.memberships[("user_ADA", workos_id)] = "org_admin"

        await mirror.poll_once()

        assert await _roles(owner, organization_id) == {ada: "org_admin"}

    async def test_an_empty_pass_moves_the_start_forward(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        async with owner() as session:
            cursor = await session.get(DirectoryEventCursor, "workos")
            assert cursor is not None
            cursor.started_at = datetime.now(UTC) - timedelta(days=60)
            await session.commit()

        await mirror.poll_once()

        async with owner() as session:
            cursor = await session.get(DirectoryEventCursor, "workos")
        assert cursor is not None
        assert cursor.started_at > datetime.now(UTC) - timedelta(minutes=10)

    async def test_a_refused_cursor_starts_again_from_now_and_checks_everything(
        self, rls_harness: RLSHarness, caplog: pytest.LogCaptureFixture
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.memberships[("user_ADA", workos_id)] = "org_admin"
        workos.reject_cursor = True

        assert await mirror.poll_once() == 0
        workos.reject_cursor = False
        await mirror.poll_once()

        assert await _roles(owner, organization_id) == {ada: "org_admin"}
        assert "starting again from now" in caplog.text
        async with owner() as session:
            [event] = await session.scalars(select(ServerAuditEvent))
        assert event.action == "directory.events_restarted"


class TestOneHolder:
    async def test_a_mirror_taken_over_writes_nothing_more(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        await _person(owner, "user_ADA")
        workos = _WorkOS()
        mirror = await _mirror(rls_harness, workos)
        await mirror.poll_once()
        workos.change("user_ADA", workos_id, "member")
        async with owner() as session:
            lease = await session.get(OwnershipLease, (MIRROR_KIND, MIRROR_KEY))
            assert lease is not None
            lease.token = 2
            await session.commit()

        with pytest.raises(TakenOver):
            await mirror.poll_once()

        assert await _roles(owner, organization_id) == {}
        async with owner() as session:
            cursor = await session.get(DirectoryEventCursor, "workos")
        assert cursor is not None and cursor.after is None


class TestDailyCheckFailures:
    async def test_one_member_failing_does_not_stop_the_rest(
        self, rls_harness: RLSHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner = rls_harness.owner
        organization_id, workos_id = await _linked(owner)
        ada = await _person(owner, "user_ADA")
        bea = await _person(owner, "user_BEA")
        workos = _WorkOS()
        workos.memberships = {
            ("user_ADA", workos_id): "member",
            ("user_BEA", workos_id): "member",
        }
        real = workos_mirror.apply_from_directory

        async def failing_for_ada(*args, **kwargs):
            if kwargs["user_id"] == ada:
                raise RuntimeError("database went away")
            return await real(*args, **kwargs)

        monkeypatch.setattr(workos_mirror, "apply_from_directory", failing_for_ada)
        mirror = await _mirror(rls_harness, workos)
        await mirror.check_once()
        assert await _roles(owner, organization_id) == {bea: "member"}

        monkeypatch.setattr(workos_mirror, "apply_from_directory", real)
        await mirror.poll_once()
        assert await _roles(owner, organization_id) == {ada: "member", bea: "member"}


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _gauges(mirror: WorkOSMirror) -> dict[str, float]:
    return {reading.spec.name: reading.value for reading in mirror.readings()}


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


class TestReporting:
    """The gauges the alerts read: while the mirror runs here, how long since
    a pass read the events through, how long the oldest organization has
    waited in the recheck, and how long since the last full check."""

    @pytest.fixture(autouse=True)
    def _passes_back_to_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(workos_mirror, "POLL_INTERVAL_SECONDS", 0.01)

    async def test_a_process_not_running_the_mirror_reports_nothing(
        self, rls_harness: RLSHarness
    ) -> None:
        mirror = await _mirror(rls_harness, _WorkOS())

        assert _gauges(mirror.mirror) == {}

    async def test_the_cursor_ages_from_the_start_until_a_pass_reads_through(
        self, rls_harness: RLSHarness
    ) -> None:
        workos = _WorkOS()
        workos.fail_events = True
        clock = _Clock(100.0)
        running = await _mirror(rls_harness, workos, clock)
        task = asyncio.create_task(running.mirror.run(running.fence))
        try:
            await _until(lambda: len(workos.asked) >= 2)
            clock.now = 160.0
            assert _gauges(running.mirror) == {
                "switch.workos.cursor_age": 60.0,
                "switch.workos.recheck.oldest_age": 0.0,
                "switch.workos.full_check.age": 60.0,
            }

            workos.fail_events = False
            asked = len(workos.asked)
            await _until(lambda: len(workos.asked) > asked + 1)
            clock.now = 190.0
            assert _gauges(running.mirror)["switch.workos.cursor_age"] == 30.0
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert _gauges(running.mirror) == {}

    async def test_a_hold_taken_again_starts_from_what_it_finds_then(
        self, rls_harness: RLSHarness
    ) -> None:
        organization_id, _ = await _linked(rls_harness.owner)
        workos = _WorkOS()
        workos.fail_members = True
        clock = _Clock(100.0)
        running = await _mirror(rls_harness, workos, clock)
        await running.check_once()
        assert running.mirror._recheck == {organization_id: 100.0}
        clock.now = 1000.0
        task = asyncio.create_task(running.mirror.run(running.fence))
        try:
            await _until(lambda: len(workos.asked) >= 1)
            assert running.mirror._recheck == {organization_id: 1000.0}
            assert _gauges(running.mirror)["switch.workos.recheck.oldest_age"] == 0.0
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    async def test_an_organization_waiting_in_the_recheck_keeps_when_it_started(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        _, workos_id = await _linked(owner)
        await _person(owner, "user_ADA")
        workos = _WorkOS()
        clock = _Clock(100.0)
        running = await _mirror(rls_harness, workos, clock)
        await running.poll_once()
        workos.change("user_ADA", workos_id, "member")
        workos.fail_role_for = "user_ADA"
        workos.fail_members = True
        task = asyncio.create_task(running.mirror.run(running.fence))
        try:
            await _until(lambda: len(workos.asked) > MAX_EVENT_ATTEMPTS + 1)
            assert _gauges(running.mirror)["switch.workos.recheck.oldest_age"] == 0.0
            clock.now = 400.0
            await _until(lambda: len(workos.asked) > MAX_EVENT_ATTEMPTS + 3)
            assert _gauges(running.mirror)["switch.workos.recheck.oldest_age"] == 300.0

            workos.fail_role_for = None
            workos.fail_members = False
            await _until(
                lambda: (
                    _gauges(running.mirror)["switch.workos.recheck.oldest_age"] == 0.0
                )
            )
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

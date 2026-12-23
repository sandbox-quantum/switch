"""Leaving an organization.

Against real Postgres, with the app `test_organization_routes.py` builds.
Removing someone from their last workspace in an organization Switch keeps
leaves them in the organization; they are offered leaving it, and may,
unless they are its org admin or still in one of its workspaces.

A linked organization, whose members WorkOS keeps, is left whatever the
person's role and from every workspace of it at once: their WorkOS
membership is deleted with the server's own API key, never through the
members service, before anything changes in Switch. WorkOS is answered in
process.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.broker import INTERNAL, ServiceError
from switch_core.db.models import (
    OrganizationAuditEvent,
    OrganizationMember,
    Package,
    Room,
    Template,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import organizations
from switch_core.gateway.invite_mail import AdminChangeEmail
from switch_core.members_service import MembersService
from switch_core.organization_directory import LocalDirectory
from switch_core.workos_directory import WorkOSDirectory
from tests.switch_core.gateway.test_member_changes_with_workos import (
    API,
    ISSUER,
    WORKOS_ORGANIZATION,
    _linked,
)
from tests.switch_core.gateway.test_organization_directory_routes import (
    _Directory,
    _with,
)
from tests.switch_core.gateway.test_organization_routes import (
    _app,
    _client,
    _key_exists,
    _name,
    _personal_key,
    _workspace,
)
from tests.switch_core.gateway.test_remove_member_deleting_owned import (
    _agent_named,
    _Agents,
    _agents_of,
    _belongings,
    _owned_agent,
    _wired,
)

pytestmark = pytest.mark.asyncio


async def _organization_of(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> str:
    async with session_factory() as session:
        tenant = await session.get(Tenant, tenant_id)
        assert tenant is not None and tenant.organization_id is not None
        return tenant.organization_id


async def _owned_things(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, owner_id: str
) -> list[tuple[type[Room | Package | Template], str]]:
    """A room, a package and a template of `owner_id`'s in `tenant_id`, each
    open to the workspace: what passes to an heir. What they keep private
    never does (`test_admin_privacy.py`'s `TestRemovingAMember`)."""
    async with tenant_session(session_factory, tenant_id) as session:
        room = Room(
            transport_room_id=f"!{_name('room')}:test",
            name=_name("room"),
            description="",
            owner_id=owner_id,
            created_by=owner_id,
            read_visibility="public",
        )
        package = Package(
            owner_id=owner_id,
            name="kit",
            description="",
            instructions="",
            read_visibility="public",
            write_visibility="private",
        )
        template = Template(
            owner_id=owner_id,
            name=_name("plan"),
            description="",
            kind="room",
            content="x",
            read_visibility="public",
            write_visibility="private",
        )
        session.add_all([room, package, template])
        await session.commit()
        return [(Room, room.id), (Package, package.id), (Template, template.id)]


async def _member_of(
    session_factory: async_sessionmaker[AsyncSession],
    organization_id: str,
    user_id: str,
) -> bool:
    async with organization_session(session_factory, organization_id) as session:
        return (
            await session.get(OrganizationMember, (organization_id, user_id))
            is not None
        )


async def test_someone_removed_from_their_last_workspace_leaves_the_organization(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ada, bob = _name("ada"), _name("bob")
    tenant_id = await _workspace(
        session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
    )
    organization_id = await _organization_of(session_factory, tenant_id)
    app = _app(session_factory)
    async with _client(app, ada, tenant_id) as client:
        removed = await client.delete(f"/tenants/{tenant_id}/members/{bob}")

    async with _client(app, bob, None) as client:
        offered = await client.get("/organizations/without-workspace")
        left = await client.post(f"/organizations/{organization_id}/leave")
        offered_after = await client.get("/organizations/without-workspace")

    assert removed.status_code == 200, removed.text
    assert offered.status_code == 200, offered.text
    assert offered.json() == [{"id": organization_id, "name": "Acme"}]
    assert left.status_code == 200, left.text
    assert offered_after.json() == []
    assert not await _member_of(session_factory, organization_id, bob)
    async with organization_session(session_factory, organization_id) as session:
        [event] = (
            await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.action == "organization.member_left"
                )
            )
        ).all()
    assert (event.actor_user_id, event.target_id) == (bob, bob)


async def test_their_last_workspace_names_the_organization_without_a_note(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Someone removed before removals were noted is still offered the
    organization their last workspace belongs to."""
    ada, bob = _name("ada"), _name("bob")
    tenant_id = await _workspace(
        session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
    )
    organization_id = await _organization_of(session_factory, tenant_id)
    async with session_factory() as session:
        membership = await session.get(TenantMember, (tenant_id, bob))
        assert membership is not None
        await session.delete(membership)
        user = await session.get(User, bob)
        assert user is not None
        user.metadata_ = {"last_tenant_id": tenant_id}
        await session.commit()

    async with _client(_app(session_factory), bob, None) as client:
        offered = await client.get("/organizations/without-workspace")

    assert offered.json() == [{"id": organization_id, "name": "Acme"}]


async def test_who_may_not_leave_this_way_is_told_why(
    session_factory: async_sessionmaker[AsyncSession],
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
    organization_id = await _organization_of(session_factory, tenant_id)
    outsider = _name("outsider")
    async with session_factory() as session:
        session.add(
            User(
                id=outsider,
                name=outsider,
                email=f"{outsider}@example.invalid",
                role="user",
            )
        )
        await session.commit()
    app = _app(session_factory)

    async with _client(app, bob, tenant_id) as client:
        still_in = await client.post(f"/organizations/{organization_id}/leave")
        offered = await client.get("/organizations/without-workspace")
    async with _client(app, cy, tenant_id) as client:
        org_admin = await client.post(f"/organizations/{organization_id}/leave")
    async with _client(app, outsider, None) as client:
        stranger = await client.post(f"/organizations/{organization_id}/leave")

    assert still_in.status_code == 409, still_in.text
    assert "still in its workspaces" in still_in.json()["detail"]
    assert offered.json() == []
    assert org_admin.status_code == 409, org_admin.text
    assert "org admin" in org_admin.json()["detail"]
    assert stranger.status_code == 404, stranger.text
    assert await _member_of(session_factory, organization_id, bob)
    assert await _member_of(session_factory, organization_id, cy)


class _KeptInADirectory(LocalDirectory):
    """A directory that keeps every organization's members, with nothing to
    ask of it: its Org Admins are Switch's to count."""

    def keeps_members_of(self, organization: object) -> bool:
        return True


async def test_an_org_admin_of_a_directory_organization_leaves_while_another_remains(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ada, cy = _name("ada"), _name("cy")
    tenant_id = await _workspace(
        session_factory, {ada: ("member", "org_admin"), cy: ("member", "org_admin")}
    )
    organization_id = await _organization_of(session_factory, tenant_id)
    app = _app(session_factory)
    app.dependency_overrides[gw_deps.get_organization_directory] = _KeptInADirectory

    async with _client(app, ada, tenant_id) as client:
        left = await client.post(f"/organizations/{organization_id}/leave")
    async with _client(app, cy, tenant_id) as client:
        last = await client.post(f"/organizations/{organization_id}/leave")

    assert left.status_code == 200, left.text
    assert not await _member_of(session_factory, organization_id, ada)
    assert last.status_code == 409, last.text
    assert last.json()["detail"] == organizations.LAST_ORGANIZATION_ADMIN_LEAVING
    assert await _member_of(session_factory, organization_id, cy)


# ── Linked organizations ─────────────────────────────────────────────────────


class _WorkOS:
    """WorkOS behind a linked organization, answered to the server's API key:
    the memberships it has, `(id, WorkOS user, role, status)`, listed as
    asked and deleted. Each deletion records whether the person was still in
    the organization in Switch at that moment. `refuses_with` answers a
    deletion with that status instead, and `unreachable` drops it. The
    members service must never be asked."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        organization_id: str,
        memberships: list[tuple[str, str, str, str]],
    ) -> None:
        self._session_factory = session_factory
        self._organization_id = organization_id
        self.memberships = memberships
        self.deletions: list[tuple[str, bool]] = []
        self.refuses_with: int | None = None
        self.unreachable = False

    async def api(self, request: httpx.Request) -> httpx.Response:
        path = "/user_management/organization_memberships"
        if request.method == "DELETE":
            if self.unreachable:
                raise httpx.ConnectError("WorkOS is down")
            if self.refuses_with is not None:
                return httpx.Response(
                    self.refuses_with, json={"message": "Not allowed."}
                )
            membership_id = request.url.path.removeprefix(f"{path}/")
            [membership] = [m for m in self.memberships if m[0] == membership_id]
            person = membership[1].removeprefix("user_")
            self.deletions.append(
                (
                    membership_id,
                    await _member_of(
                        self._session_factory, self._organization_id, person
                    ),
                )
            )
            self.memberships.remove(membership)
            return httpx.Response(202)
        assert request.url.path == path
        assert request.url.params["organization_id"] == WORKOS_ORGANIZATION
        statuses = request.url.params.get_list("statuses") or ["active"]
        subject = request.url.params.get("user_id")
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": membership_id,
                        "user_id": user_id,
                        "organization_id": WORKOS_ORGANIZATION,
                        "role": {"slug": role},
                        "status": status,
                    }
                    for membership_id, user_id, role, status in self.memberships
                    if subject in (None, user_id) and status in statuses
                ],
                "list_metadata": {"after": None},
            },
        )

    def members_service(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"the members service was asked: {request.url}")


class _Mailer:
    def __init__(self) -> None:
        self.sent: list[AdminChangeEmail] = []

    async def send_invitation(self, invite: object) -> None:
        raise AssertionError("no invitation is sent here")

    async def send_admin_change(self, email: AdminChangeEmail) -> None:
        self.sent.append(email)


def _linked_app(
    session_factory: async_sessionmaker[AsyncSession],
    workos: _WorkOS,
    mailer: _Mailer | None = None,
) -> tuple[FastAPI, _Agents]:
    app = _app(session_factory, mailer=mailer)  # type: ignore[arg-type]
    directory = WorkOSDirectory(
        httpx.AsyncClient(transport=httpx.MockTransport(workos.api)),
        "workos-api-key-placeholder",
        API,
        ISSUER,
        MembersService(
            httpx.AsyncClient(transport=httpx.MockTransport(workos.members_service)),
            "https://members.example.test",
        ),
    )
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: directory
    agents = _Agents(session_factory, None)
    _wired(app, session_factory, agents)
    return app, agents


async def _linked_organization(
    session_factory: async_sessionmaker[AsyncSession],
    members: dict[str, tuple[str, str]],
    *,
    workos_admins: set[str] | None = None,
) -> tuple[str, str, _WorkOS]:
    """A workspace of a linked organization with `members`, each listed in
    WorkOS as `om_<name>` (active), as `org_admin` there when they are one in
    Switch, or when named in `workos_admins`. Returns (tenant,
    organization, WorkOS)."""
    tenant_id, organization_id = await _linked(session_factory, members)
    admins = (
        {name for name, (_, role) in members.items() if role == "org_admin"}
        if workos_admins is None
        else workos_admins
    )
    workos = _WorkOS(
        session_factory,
        organization_id,
        [
            (
                f"om_{name}",
                f"user_{name}",
                "org_admin" if name in admins else "viewer",
                "active",
            )
            for name in members
        ],
    )
    return tenant_id, organization_id, workos


async def _in_workspace(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, user_id: str
) -> bool:
    async with tenant_session(session_factory, tenant_id) as session:
        return await session.get(TenantMember, (tenant_id, user_id)) is not None


async def _owner(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    model: type[Room | Package | Template],
    row_id: str,
) -> str | None:
    async with tenant_session(session_factory, tenant_id) as session:
        row = await session.get(model, row_id)
    assert row is not None
    return row.owner_id


def _tenant_claim(response: httpx.Response) -> str | None:
    """The workspace the session the response re-minted selects."""
    token = response.cookies.get("switch_auth")
    assert token is not None, "the session was not re-minted"
    claim: str | None = jwt.decode(token, options={"verify_signature": False}).get(
        "tenant_id"
    )
    return claim


async def _admin_since(
    session_factory: async_sessionmaker[AsyncSession],
    organization_id: str,
    user_id: str,
    days_ago: int,
) -> None:
    async with organization_session(session_factory, organization_id) as session:
        member = await session.get(OrganizationMember, (organization_id, user_id))
        assert member is not None
        member.created_at = datetime.now(UTC) - timedelta(days=days_ago)  # type: ignore[assignment]
        await session.commit()


class TestLeavingALinkedOrganization:
    async def test_a_member_leaves_every_workspace_and_workos_first(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )
        workos.memberships += [
            (f"om_{bob}_inactive", f"user_{bob}", "viewer", "inactive"),
            (f"om_{bob}_pending", f"user_{bob}", "viewer", "pending"),
        ]
        key = await _personal_key(session_factory, tenant_id, bob)
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, bob, tenant_id) as client:
            left = await client.post(f"/organizations/{organization_id}/leave")

        assert left.status_code == 200, left.text
        assert left.json() == {"ok": True, "warning": None, "deleted": None}
        # Every membership of theirs, in every status, went at WorkOS while
        # Switch still had them.
        assert sorted(workos.deletions) == [
            (f"om_{bob}", True),
            (f"om_{bob}_inactive", True),
            (f"om_{bob}_pending", True),
        ]
        assert [m[0] for m in workos.memberships] == [f"om_{ada}"]
        assert not await _member_of(session_factory, organization_id, bob)
        assert not await _in_workspace(session_factory, tenant_id, bob)
        assert not await _key_exists(session_factory, key)
        assert _tenant_claim(left) is None
        async with organization_session(session_factory, organization_id) as session:
            [event] = (
                await session.scalars(
                    select(OrganizationAuditEvent).where(
                        OrganizationAuditEvent.organization_id == organization_id,
                        OrganizationAuditEvent.action == "organization.member_left",
                    )
                )
            ).all()
        assert (event.actor_user_id, event.target_id) == (bob, bob)
        assert event.details == {"role": "member"}

    async def test_someone_in_another_organization_moves_to_its_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, cy = _name("ada"), _name("cy")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), cy: ("member", "member")}
        )
        elsewhere = await _workspace(
            session_factory, {_name("eve"): ("admin", "org_admin")}
        )
        async with session_factory() as session:
            session.add(TenantMember(tenant_id=elsewhere, user_id=cy, role="member"))
            await session.commit()
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, cy, tenant_id) as client:
            left = await client.post(f"/organizations/{organization_id}/leave")

        assert left.status_code == 200, left.text
        assert _tenant_claim(left) == elsewhere
        assert await _in_workspace(session_factory, elsewhere, cy)

    async def test_what_they_own_goes_to_the_longest_standing_other_org_admin(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Its Org Admins hold no admin row in a linked organization's
        workspace, so nobody there would otherwise receive it."""
        ada, cy, bob = _name("ada"), _name("cy"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory,
            {
                cy: ("member", "org_admin"),
                ada: ("member", "org_admin"),
                bob: ("member", "member"),
            },
        )
        await _admin_since(session_factory, organization_id, ada, days_ago=30)
        await _admin_since(session_factory, organization_id, cy, days_ago=2)
        owned = await _owned_things(session_factory, tenant_id, bob)
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, bob, tenant_id) as client:
            preview = await client.get(f"/organizations/{organization_id}/leave")
            left = await client.post(f"/organizations/{organization_id}/leave")

        assert preview.status_code == 200, preview.text
        [workspace] = preview.json()["workspaces"]
        assert workspace["handed_over_to"] == {
            "id": ada,
            "name": ada,
            "email": f"{ada}@example.invalid",
        }
        assert left.status_code == 200, left.text
        for model, row_id in owned:
            assert await _owner(session_factory, tenant_id, model, row_id) == ada

    async def test_an_admin_removal_hands_over_the_same_way(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """An Org Admin reaching the workspace through the organization alone
        removes someone: the organization's longest-standing other Org Admin
        receives what they owned."""
        ada, cy, bob = _name("ada"), _name("cy"), _name("bob")
        tenant_id = await _workspace(
            session_factory,
            {
                ada: ("member", "org_admin"),
                cy: ("member", "org_admin"),
                bob: ("member", "member"),
            },
        )
        organization_id = await _organization_of(session_factory, tenant_id)
        await _admin_since(session_factory, organization_id, ada, days_ago=30)
        await _admin_since(session_factory, organization_id, cy, days_ago=2)
        async with session_factory() as session:
            membership = await session.get(TenantMember, (tenant_id, cy))
            assert membership is not None
            await session.delete(membership)
            await session.commit()
        owned = await _owned_things(session_factory, tenant_id, bob)
        directory = _Directory(None)

        async with _client(_with(session_factory, directory), cy, tenant_id) as client:
            removed = await client.delete(f"/organizations/current/members/{bob}")

        assert removed.status_code == 200, removed.text
        assert directory.asked == [("remove", organization_id, bob)]
        for model, row_id in owned:
            assert await _owner(session_factory, tenant_id, model, row_id) == ada

    async def test_owning_agents_is_refused_until_their_deletion_is_confirmed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        name = await _agent_named(session_factory, tenant_id, agent_id)
        app, agents = _linked_app(session_factory, workos)

        async with _client(app, bob, tenant_id) as client:
            refused = await client.post(f"/organizations/{organization_id}/leave")
            refused_workos = list(workos.deletions)
            left = await client.post(
                f"/organizations/{organization_id}/leave",
                params={"delete_owned": "true"},
            )

        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["error"] == "owns_agents"
        assert detail["message"].startswith("Leaving would delete the agents you own")
        assert name in detail["message"]
        assert detail["owned"]["agents"] == [name]
        assert refused_workos == []
        assert left.status_code == 200, left.text
        assert left.json()["deleted"] == {"agents": 1, "machines": 0, "cloud_boxes": 0}
        assert agents.deleted == [agent_id]
        assert workos.deletions == [(f"om_{bob}", True)]
        assert not await _member_of(session_factory, organization_id, bob)

    async def test_an_org_admin_leaves_while_another_remains_who_is_told(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, cy = _name("ada"), _name("cy")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), cy: ("member", "org_admin")}
        )
        mailer = _Mailer()
        app, _ = _linked_app(session_factory, workos, mailer)

        async with _client(app, cy, tenant_id) as client:
            left = await client.post(f"/organizations/{organization_id}/leave")

        assert left.status_code == 200, left.text
        assert workos.deletions == [(f"om_{cy}", True)]
        assert not await _member_of(session_factory, organization_id, cy)
        assert await _member_of(session_factory, organization_id, ada)
        assert {email.to for email in mailer.sent} >= {f"{ada}@example.invalid"}


class TestWhenLeavingIsRefused:
    """Each refusal answers 409 with what to do first, and changes nothing in
    Switch or at WorkOS."""

    async def _refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        workos: _WorkOS,
        tenant_id: str,
        organization_id: str,
        who: str,
    ) -> tuple[httpx.Response, httpx.Response]:
        app, _ = _linked_app(session_factory, workos)
        async with _client(app, who, tenant_id) as client:
            preview = await client.get(f"/organizations/{organization_id}/leave")
            refused = await client.post(f"/organizations/{organization_id}/leave")
        assert refused.status_code == 409, refused.text
        assert preview.status_code == 200, preview.text
        assert preview.json()["refusal"] == refused.json()["detail"]
        assert workos.deletions == []
        assert await _member_of(session_factory, organization_id, who)
        assert await _in_workspace(session_factory, tenant_id, who)
        return preview, refused

    async def test_the_last_org_admin(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory,
            {ada: ("member", "org_admin"), bob: ("member", "member")},
            # WorkOS lists another, but Switch's own rows decide too.
            workos_admins={ada, bob},
        )

        _, refused = await self._refused(
            session_factory, workos, tenant_id, organization_id, ada
        )

        assert refused.json()["detail"] == organizations.LAST_ORGANIZATION_ADMIN_LEAVING
        assert "Make someone else an Org Admin first" in refused.json()["detail"]

    async def test_another_org_admin_switch_lists_but_workos_no_longer_does(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, cy = _name("ada"), _name("cy")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory,
            {ada: ("member", "org_admin"), cy: ("member", "org_admin")},
            workos_admins={ada},
        )

        _, refused = await self._refused(
            session_factory, workos, tenant_id, organization_id, ada
        )

        assert refused.json()["detail"] == organizations.LAST_ORGANIZATION_ADMIN_LEAVING

    async def test_the_last_admin_of_a_workspace_others_are_in(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, dee, bob = _name("ada"), _name("dee"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory,
            {
                ada: ("member", "org_admin"),
                dee: ("admin", "member"),
                bob: ("member", "member"),
            },
        )

        _, refused = await self._refused(
            session_factory, workos, tenant_id, organization_id, dee
        )

        assert refused.json()["detail"] == (
            "You're the only admin of the workspace Acme, and others are still "
            "in it. Make someone else its admin first."
        )


class TestWhenWorkOSFails:
    """Nothing changes in Switch when WorkOS refuses or can't be reached;
    what was deleted at the person's confirmation stays deleted, and the
    answer says so."""

    @pytest.mark.parametrize(
        ("failure", "said"),
        [
            ("refuses", "WorkOS refused to remove your membership (it answered 403)."),
            ("unreachable", "could not be reached"),
        ],
    )
    async def test_nothing_changes_in_switch(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        failure: str,
        said: str,
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )
        if failure == "refuses":
            workos.refuses_with = 403
        else:
            workos.unreachable = True
        key = await _personal_key(session_factory, tenant_id, bob)
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, bob, tenant_id) as client:
            failed = await client.post(f"/organizations/{organization_id}/leave")

        assert failed.status_code == 503, failed.text
        assert said in failed.json()["detail"]
        assert failed.json()["detail"].endswith("Nothing was changed.")
        assert await _member_of(session_factory, organization_id, bob)
        assert await _in_workspace(session_factory, tenant_id, bob)
        assert await _key_exists(session_factory, key)

    async def test_agents_deleted_first_stay_deleted_and_nothing_else_changes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )
        workos.refuses_with = 403
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        app, agents = _linked_app(session_factory, workos)

        async with _client(app, bob, tenant_id) as client:
            failed = await client.post(
                f"/organizations/{organization_id}/leave",
                params={"delete_owned": "true"},
            )

        assert failed.status_code == 503, failed.text
        assert failed.json()["detail"].endswith(
            "The agents, devices and Switch Cloud boxes already deleted stay deleted; "
            "nothing else was changed."
        )
        assert agents.deleted == [agent_id]
        assert await _agents_of(session_factory, tenant_id, bob) == []
        assert await _member_of(session_factory, organization_id, bob)
        assert await _in_workspace(session_factory, tenant_id, bob)

    async def test_switch_failing_once_workos_removed_them_is_said(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )

        async def failing(*args: object, **kwargs: object) -> None:
            raise ServiceError(
                502, INTERNAL, "A connection could not be revoked.", retryable=True
            )

        monkeypatch.setattr(organizations, "remove_membership", failing)
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, bob, tenant_id) as client:
            failed = await client.post(f"/organizations/{organization_id}/leave")

        assert failed.status_code == 502, failed.text
        assert failed.json()["detail"] == (
            "A connection could not be revoked. They've been removed from the "
            "organization in its account, and Switch finishes taking them out of "
            "its workspaces shortly."
        )
        assert workos.deletions == [(f"om_{bob}", True)]


class TestThePreview:
    async def test_it_says_what_leaving_would_do_and_changes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )
        agent_id = await _owned_agent(session_factory, tenant_id, bob)
        name = await _agent_named(session_factory, tenant_id, agent_id)
        owned = await _belongings(session_factory, tenant_id, bob)
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, bob, None) as client:
            preview = await client.get(f"/organizations/{organization_id}/leave")
            left = await client.post(
                f"/organizations/{organization_id}/leave",
                params={"delete_owned": "true"},
            )

        assert preview.status_code == 200, preview.text
        assert preview.json() == {
            "organization": {"id": organization_id, "name": "Acme"},
            "linked": True,
            "workspaces": [
                {
                    "id": tenant_id,
                    "name": "Acme",
                    "handed_over_to": {
                        "id": ada,
                        "name": ada,
                        "email": f"{ada}@example.invalid",
                    },
                }
            ],
            "belongings": {
                "agents": [name],
                "machines": 1,
                "cloud_boxes": 1,
                "service_connections": 0,
                "handed_over": {"room": 1},
                "rooms_kept": 0,
            },
            "refusal": None,
        }
        assert left.status_code == 200, left.text
        assert left.json()["deleted"] == {"agents": 1, "machines": 1, "cloud_boxes": 1}
        assert await _owner(session_factory, tenant_id, Room, owned["room"]) == ada

    async def test_a_chat_they_started_is_counted_as_kept_and_stays_theirs(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
        )
        async with tenant_session(session_factory, tenant_id) as session:
            chat = Room(
                transport_room_id=f"!{_name('chat')}:test",
                name=_name("chat"),
                description="",
                owner_id=bob,
                created_by=bob,
                read_visibility="private",
                metadata_={"chat_operation_id": _name("op")},
            )
            session.add(chat)
            await session.commit()
            chat_id = chat.id
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, bob, None) as client:
            preview = await client.get(f"/organizations/{organization_id}/leave")
            left = await client.post(f"/organizations/{organization_id}/leave")

        assert preview.status_code == 200, preview.text
        assert preview.json()["belongings"]["rooms_kept"] == 1
        assert preview.json()["belongings"]["handed_over"] == {}
        assert left.status_code == 200, left.text
        assert await _owner(session_factory, tenant_id, Room, chat_id) == bob

    async def test_an_org_admin_sees_the_workspaces_they_reach_through_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, cy = _name("ada"), _name("cy")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin"), cy: ("member", "org_admin")}
        )
        async with session_factory() as session:
            membership = await session.get(TenantMember, (tenant_id, cy))
            assert membership is not None
            await session.delete(membership)
            await session.commit()
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, cy, tenant_id) as client:
            preview = await client.get(f"/organizations/{organization_id}/leave")

        assert preview.status_code == 200, preview.text
        assert [w["id"] for w in preview.json()["workspaces"]] == [tenant_id]
        assert preview.json()["refusal"] is None

    async def test_someone_not_in_it_is_told_so(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = _name("ada")
        tenant_id, organization_id, workos = await _linked_organization(
            session_factory, {ada: ("member", "org_admin")}
        )
        outsider = _name("outsider")
        async with session_factory() as session:
            session.add(
                User(
                    id=outsider,
                    name=outsider,
                    email=f"{outsider}@example.invalid",
                    role="user",
                )
            )
            await session.commit()
        app, _ = _linked_app(session_factory, workos)

        async with _client(app, outsider, None) as client:
            stranger = await client.get(f"/organizations/{organization_id}/leave")
            nowhere = await client.get("/organizations/no-such-organization/leave")

        assert stranger.status_code == 404, stranger.text
        assert stranger.json()["detail"] == "Not a member of this organization"
        assert nowhere.status_code == 404, nowhere.text

    async def test_an_organization_switch_keeps_answers_as_leaving_would(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        organization_id = await _organization_of(session_factory, tenant_id)
        app = _app(session_factory)

        async with _client(app, bob, tenant_id) as client:
            still_in = await client.get(f"/organizations/{organization_id}/leave")
            refused = await client.post(f"/organizations/{organization_id}/leave")
        async with _client(app, ada, tenant_id) as client:
            await client.delete(f"/tenants/{tenant_id}/members/{bob}")
        async with _client(app, bob, None) as client:
            free = await client.get(f"/organizations/{organization_id}/leave")

        assert still_in.status_code == 200, still_in.text
        assert still_in.json()["linked"] is False
        assert still_in.json()["workspaces"] == []
        assert still_in.json()["refusal"] == refused.json()["detail"]
        assert free.json()["refusal"] is None

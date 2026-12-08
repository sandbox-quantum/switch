"""Creating an organization where organizations are kept in WorkOS: through
the members service, with the creator's own token, so the account exists in
every product sharing the environment, then linked here with its one
workspace, which is never added to or deleted.

Against Postgres, through the real routes, with WorkOS and the members
service answered in process.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import jwt
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import workos_directory
from switch_core.db.models import (
    OidcIdentity,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.admin_tokens import CREATING_AN_ORGANIZATION, SIGN_IN_ENDED
from switch_core.gateway.auth import LINKED_ORGANIZATION_REFUSAL
from switch_core.gateway.directory_errors import (
    CONNECT_IT_AGAIN,
    NOT_IN_IT_ANY_MORE,
    OPERATOR_CANNOT_CREATE,
)
from switch_core.gateway.license_acceptance import current_license
from switch_core.gateway.license_acceptance import router as license_router
from switch_core.gateway.tenants import LAST_OPEN_WORKSPACE
from switch_core.gateway.workspace_creation import ensure_default_workspace
from tests.switch_core.gateway.test_member_changes_with_workos import (
    ISSUER,
    WORKOS_ORGANIZATION,
    _client_on,
    _linked,
    _signed_in_through_workos,
    _with,
    _WorkOS,
)
from tests.switch_core.gateway.test_organization_directory_routes import (
    _FailingLifecycle,
)
from tests.switch_core.gateway.test_organization_routes import (
    _KEYRING,
    _app,
    _client,
    _FakeClientLifecycle,
    _name,
    _operator,
    _user,
    _workspaces_created,
)
from tests.switch_core.gateway.test_tenant_resolution import _session_app


class _Accounts(_WorkOS):
    """`_WorkOS`, with the members service creating accounts: each person
    gets one, named as they first asked, and is answered with it after.
    Whoever asks is listed in it as `creator_role` from then on (None: not
    at all), and as a member of `elsewhere` throughout. With `trust_creator`,
    that WorkOS user made the account in Trust already: it's listed for them
    from the start, recorded as theirs."""

    def __init__(self) -> None:
        super().__init__({})
        self.created: list[tuple[str, str]] = []
        self.names: dict[str, str] = {}
        self.invitations: list[dict[str, str]] = []
        self.invitation_calls: list[tuple[str, str, str]] = []
        self.creator_role: str | None = "org_admin"
        self.read_back_fails = False
        self.elsewhere: str | None = None
        self.memberships_fail = False
        self.trust_creator: str | None = None

    def api(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/organizations/"):
            organization = request.url.path.removeprefix("/organizations/")
            if organization != WORKOS_ORGANIZATION:
                return httpx.Response(
                    200,
                    json={
                        "id": organization,
                        "name": "Someone else's",
                        "metadata": {"created_by": "user_SOMEONE_ELSE"},
                    },
                )
            if self.read_back_fails:
                return httpx.Response(503, json={"message": "Unavailable."})
            metadata = {"tenant_id": "ten_EXAMPLE"}
            if self.trust_creator is not None:
                metadata["created_by"] = self.trust_creator
            return httpx.Response(
                200,
                json={
                    "id": WORKOS_ORGANIZATION,
                    "name": next(iter(self.names.values()), "Made in Trust"),
                    "metadata": metadata,
                },
            )
        if request.url.path == "/user_management/organization_memberships":
            return self._memberships(request)
        return super().api(request)

    def _memberships(self, request: httpx.Request) -> httpx.Response:
        if self.memberships_fail:
            return httpx.Response(503, json={"message": "Unavailable."})
        listed = []
        if self.elsewhere is not None:
            listed.append((self.elsewhere, "om_elsewhere", "member"))
        if (self.created or self.trust_creator is not None) and (
            self.creator_role is not None
        ):
            listed.append((WORKOS_ORGANIZATION, "om_creator", self.creator_role))
        asked = request.url.params.get("organization_id")
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": membership_id,
                        "user_id": request.url.params["user_id"],
                        "organization_id": organization,
                        "role": {"slug": role},
                    }
                    for organization, membership_id, role in listed
                    if asked in (None, organization)
                ],
                "list_metadata": {"after": None},
            },
        )

    def members_service(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/auth/tenants/invitations"):
            return self._invitations(request)
        if request.url.path != "/v1/auth/tenants":
            return super().members_service(request)
        token = request.headers["Authorization"]
        name = json.loads(request.content)["name"]
        self.created.append((token, name))
        self.names.setdefault(token, name)
        return httpx.Response(201, json={"org_id": WORKOS_ORGANIZATION})

    def _invitations(self, request: httpx.Request) -> httpx.Response:
        """auth-gateway's invitation routes, recording each call with the
        organization its token was issued for."""
        token = request.headers["Authorization"].removeprefix("Bearer ")
        organization = jwt.decode(token, options={"verify_signature": False})["org_id"]
        path = request.url.path.removeprefix("/v1/auth/tenants/invitations")
        self.invitation_calls.append((request.method, path, organization))
        if request.method == "POST" and path == "":
            body = json.loads(request.content)
            number = len(self.invitations) + 1
            invitation = {
                "id": f"invitation_{number}",
                "email": body["email"],
                "role": body["role"],
                "state": "pending",
                "organization_id": organization,
                "created_at": "2026-11-25T19:00:00.123456789Z",
                "expires_at": "2026-12-02T19:00:00Z",
                "accept_invitation_url": (
                    f"https://rooms.example.test/invite?invitation_token=tok{number}"
                ),
            }
            self.invitations.append(invitation)
            return httpx.Response(201, json=invitation)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": self.invitations,
                    "total": len(self.invitations),
                    "limit": 100,
                    "offset": 0,
                },
            )
        return httpx.Response(204 if request.method == "DELETE" else 200, json={})


async def _accept_the_license(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> None:
    async with session_factory() as session:
        user = await session.get(User, user_id)
        assert user is not None
        await UserStore().record_license_acceptance(
            session, user, current_license().version
        )
        await session.commit()


async def _signed_in_newcomer(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    license_accepted: bool = True,
) -> tuple[str, str]:
    ada = await _user(session_factory, "user")
    if license_accepted:
        await _accept_the_license(session_factory, ada)
    async with session_factory() as session:
        session.add(OidcIdentity(user_id=ada, iss=ISSUER, sub=f"user_{ada}"))
        await session.commit()
    return ada, await _signed_in_through_workos(session_factory, ada)


def _capped(app: FastAPI) -> FastAPI:
    """`app`, on a server where each person creates one organization, with
    one workspace (`GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE`)."""
    config = app.dependency_overrides[gw_deps.get_config]()
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        **{**vars(config), "one_organization_one_workspace": True}
    )
    return app


async def _organizations_created(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> int:
    async with session_factory() as session:
        user = await session.get(User, user_id)
    assert user is not None
    return user.organizations_created


class TestCreating:
    async def test_nothing_is_created_there_before_the_license_is_accepted(
        self, session_factory
    ) -> None:
        """Someone in no workspace yet reads and accepts the license, then
        creates: the order onboarding takes."""
        ada, isid = await _signed_in_newcomer(session_factory, license_accepted=False)
        workos = _Accounts()
        app = _with(session_factory, workos)
        app.include_router(license_router)

        async with _client_on(app, ada, None, isid) as client:
            refused = await client.post("/organizations", json={"name": "Acme"})
            asked = await client.get("/auth/me/license")
            accepted = await client.put(
                "/auth/me/license", json={"version": asked.json()["version"]}
            )
            created = await client.post("/organizations", json={"name": "Acme"})

        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "license_first"
        assert refused.json()["retryable"] is False
        # A string, as a client from before the code reads it.
        assert refused.json()["detail"].startswith("Accept the Switch license")
        assert (
            "Open https://rooms.example.test to read and accept it."
            in (refused.json()["detail"])
        )
        assert asked.status_code == 200, asked.text
        assert asked.json()["accepted_version"] is None
        assert accepted.status_code == 200, accepted.text
        assert created.status_code == 201, created.text
        assert len(workos.created) == 1

    async def test_it_is_created_there_with_the_creators_token_and_linked_here(
        self, session_factory
    ) -> None:
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()

        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            response = await client.post(
                "/organizations", json={"name": "Acme", "workspace_name": "Research"}
            )

        assert response.status_code == 201, response.text
        # Renewed on no organization: the creator has none yet.
        assert workos.refreshes == [
            {"refresh_token": "refresh-1", "organization_id": None}
        ]
        [(authorization, name)] = workos.created
        assert name == "Acme"
        assert authorization.startswith("Bearer ")
        body = response.json()
        async with session_factory() as session:
            organization = await session.get(Organization, body["organization"]["id"])
        assert organization is not None
        assert (organization.workos_organization_id, organization.customer_id) == (
            WORKOS_ORGANIZATION,
            "ten_example",
        )
        # Its one workspace, named as WorkOS names it, whatever was asked.
        assert body["workspace"]["name"] == "Default"
        assert await _workspaces_created(session_factory, ada) == 1

    async def test_one_already_linked_here_opens_for_its_creator(
        self, session_factory
    ) -> None:
        """The first attempt's workspace couldn't be made, so nothing was
        counted. With one organization per person, WorkOS answers the next
        with the same account, which Switch already follows: it opens with
        its workspace, and nothing new is made."""
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        failing = _capped(_with(session_factory, workos))
        failing.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: (
            _FailingLifecycle()
        )

        async with _client_on(failing, ada, None, isid) as client:
            with pytest.raises(RuntimeError, match="provisioning failed"):
                await client.post("/organizations", json={"name": "Acme"})
        assert await _organizations_created(session_factory, ada) == 0
        async with _client_on(
            _capped(_with(session_factory, workos)), ada, None, isid
        ) as client:
            again = await client.post("/organizations", json={"name": "Second"})

        assert again.status_code == 201, again.text
        assert again.json()["organization"]["name"] == "Acme"
        assert again.json()["workspace"]["name"] == "Default"
        assert len(workos.created) == 2
        async with session_factory() as session:
            linked = (
                await session.scalars(
                    select(Organization.id).where(
                        Organization.workos_organization_id == WORKOS_ORGANIZATION
                    )
                )
            ).all()
        assert linked == [again.json()["organization"]["id"]]
        assert await _organizations_created(session_factory, ada) == 0

    async def test_with_one_organization_per_person_it_is_counted(
        self, session_factory
    ) -> None:
        ada, isid = await _signed_in_newcomer(session_factory)

        async with _client_on(
            _capped(_with(session_factory, _Accounts())), ada, None, isid
        ) as client:
            created = await client.post("/organizations", json={"name": "Acme"})
            again = await client.post("/organizations", json={"name": "Second"})

        assert created.status_code == 201, created.text
        assert await _organizations_created(session_factory, ada) == 1
        assert again.status_code == 409, again.text

    async def test_a_member_of_an_organization_there_makes_their_own(
        self, session_factory
    ) -> None:
        """A member with a workspace in someone else's linked organization."""
        bob = await _member_of_a_linked_organization(session_factory)
        await _accept_the_license(session_factory, bob)
        async with session_factory() as session:
            theirs = await session.scalar(
                select(Organization)
                .join(OrganizationMember)
                .where(OrganizationMember.user_id == bob)
            )
            assert theirs is not None
            theirs.workos_organization_id = "org_SOMEONE_ELSES"
            await session.commit()
        isid = await _signed_in_through_workos(session_factory, bob)
        workos = _Accounts()
        workos.elsewhere = "org_SOMEONE_ELSES"

        async with _client_on(
            _with(session_factory, workos), bob, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Bob's Own"})

        assert response.status_code == 201, response.text
        assert len(workos.created) == 1
        body = response.json()
        assert body["organization"]["role"] == "org_admin"
        async with session_factory() as session:
            organization = await session.get(Organization, body["organization"]["id"])
            workspaces = (
                await session.scalars(
                    select(Tenant.name).where(
                        Tenant.organization_id == body["organization"]["id"]
                    )
                )
            ).all()
        assert organization is not None
        assert organization.workos_organization_id == WORKOS_ORGANIZATION
        assert workspaces == ["Default"]

    async def test_one_its_creator_made_in_trust_is_connected_by_creating(
        self, session_factory
    ) -> None:
        """auth-gateway answers its creator with the account they made, so
        their membership of it doesn't refuse them, and the session offers
        it."""
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.trust_creator = f"user_{ada}"

        async with _client(_session_with(session_factory, workos), ada, None) as client:
            session = (await client.get("/auth/session")).json()
        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert (
            session["can_create_workspace"],
            session["in_unfollowed_organization"],
        ) == (True, False)
        assert response.status_code == 201, response.text
        assert response.json()["organization"]["role"] == "org_admin"
        async with session_factory() as db:
            linked = await db.scalar(
                select(Organization.id).where(
                    Organization.workos_organization_id == WORKOS_ORGANIZATION
                )
            )
        assert linked == response.json()["organization"]["id"]

    async def test_its_creator_in_another_organization_too_gets_their_own(
        self, session_factory
    ) -> None:
        """auth-gateway answers someone who created an organization with that
        one, whatever else they're in, so creating connects it and makes no
        other."""
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.trust_creator = f"user_{ada}"
        workos.elsewhere = "org_SOMEONE_ELSES"

        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 201, response.text
        async with session_factory() as db:
            linked = (
                await db.scalars(
                    select(Organization.workos_organization_id).where(
                        Organization.workos_organization_id.is_not(None)
                    )
                )
            ).all()
        assert linked == [WORKOS_ORGANIZATION]

    async def test_one_created_but_not_read_back_is_connected_by_trying_again(
        self, session_factory
    ) -> None:
        """Trying again isn't refused for the membership the first attempt
        gave them there."""
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.read_back_fails = True

        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            failed = await client.post("/organizations", json={"name": "Acme"})
            workos.read_back_fails = False
            again = await client.post("/organizations", json={"name": "Acme"})

        assert failed.status_code == 503, failed.text
        assert failed.json()["detail"].startswith(
            "Your organization was created in your organization's account, but "
            "Switch couldn't read it back to connect it"
        )
        assert failed.json()["detail"].endswith(
            "Try again in a moment: trying again connects the same one."
        )
        assert again.status_code == 201, again.text
        async with session_factory() as session:
            user = await session.get(User, ada)
        assert user is not None
        assert user.created_directory_organization_id == WORKOS_ORGANIZATION

    async def test_a_role_that_cannot_be_read_says_trying_again_connects_it(
        self, session_factory
    ) -> None:
        """The organization exists there by then, and trying again isn't
        refused for the membership it gave them."""
        ada, isid = await _signed_in_newcomer(session_factory)

        class _RoleUnreadable(_Accounts):
            def _memberships(self, request: httpx.Request) -> httpx.Response:
                if "organization_id" in request.url.params:
                    return httpx.Response(503, json={"message": "Unavailable."})
                return super()._memberships(request)

        workos = _RoleUnreadable()
        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            failed = await client.post("/organizations", json={"name": "Acme"})

        assert failed.status_code == 503, failed.text
        assert failed.json()["detail"].endswith(CONNECT_IT_AGAIN)
        async with session_factory() as db:
            user = await db.get(User, ada)
        assert user is not None
        assert user.created_directory_organization_id == WORKOS_ORGANIZATION

    async def test_a_creator_listed_as_a_member_joins_as_one(
        self, session_factory
    ) -> None:
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.creator_role = "member"

        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 201, response.text
        body = response.json()
        assert body["organization"]["role"] == "member"
        assert body["workspace"]["organization_role"] == "member"
        async with session_factory() as session:
            member = await session.get(
                OrganizationMember, (body["organization"]["id"], ada)
            )
        assert member is not None and member.role == "member"

    async def test_a_creator_no_longer_in_it_is_refused(
        self, session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """WorkOS still answers with the account they made before, which
        they have since left or been removed from."""
        monkeypatch.setattr(workos_directory, "_CREATOR_ROLE_WAITS", (0.0, 0.0))
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.creator_role = None

        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 409, response.text
        assert response.json()["detail"] == NOT_IN_IT_ANY_MORE
        async with session_factory() as session:
            assert (
                await session.scalar(
                    select(Organization.id).where(
                        Organization.workos_organization_id == WORKOS_ORGANIZATION
                    )
                )
                is None
            )
        assert await _workspaces_created(session_factory, ada) == 0

    async def test_the_creator_has_no_admin_row_in_its_workspace(
        self, session_factory
    ) -> None:
        """Its Org Admins administer it through the organization."""
        ada, isid = await _signed_in_newcomer(session_factory)

        async with _client_on(
            _with(session_factory, _Accounts()), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 201, response.text
        workspace = response.json()["workspace"]
        assert (workspace["role"], workspace["organization_role"]) == (
            "member",
            "org_admin",
        )
        async with tenant_session(session_factory, workspace["id"]) as session:
            member = await session.get(TenantMember, (workspace["id"], ada))
        assert member is not None and member.role == "member"

    async def test_the_cap_reached_meanwhile_counts_nothing_and_makes_nothing(
        self, session_factory
    ) -> None:
        """Another creation of theirs used the last allowance while
        auth-gateway answered this one."""
        ada, isid = await _signed_in_newcomer(session_factory)

        class _Meanwhile(_Accounts):
            async def members_service(self, request: httpx.Request) -> httpx.Response:
                if request.url.path == "/v1/auth/tenants":
                    async with session_factory() as session:
                        user = await session.get(User, ada)
                        assert user is not None
                        user.workspaces_created = 3
                        await session.commit()
                return super().members_service(request)

        async with _client_on(
            _with(session_factory, _Meanwhile()), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 403, response.text
        async with session_factory() as session:
            assert (
                await session.scalar(
                    select(Organization.id).where(
                        Organization.workos_organization_id == WORKOS_ORGANIZATION
                    )
                )
                is None
            )
        assert await _workspaces_created(session_factory, ada) == 3
        assert await _organizations_created(session_factory, ada) == 0

    async def test_a_sign_in_at_the_same_moment_makes_no_second_workspace(
        self, session_factory
    ) -> None:
        """A sign-in reaching the new organization while its Default is
        being made skips it, rather than making another."""
        ada, isid = await _signed_in_newcomer(session_factory)
        signed_in: list[object] = []

        class _SignInMeanwhile(_FakeClientLifecycle):
            async def create_tenant(self, name, slug, organization_id):
                signed_in.append(
                    await ensure_default_workspace(
                        session_factory,
                        _FakeClientLifecycle(session_factory),
                        UserStore(),
                        organization_id,
                        source="sign_in",
                        wait_for_lock=False,
                        actor_id=None,
                    )
                )
                return await super().create_tenant(name, slug, organization_id)

        app = _with(session_factory, _Accounts())
        app.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: (
            _SignInMeanwhile(session_factory)
        )
        async with _client_on(app, ada, None, isid) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 201, response.text
        assert signed_in == [None]
        organization_id = response.json()["organization"]["id"]
        async with session_factory() as session:
            workspaces = (
                await session.scalars(
                    select(Tenant.id).where(Tenant.organization_id == organization_id)
                )
            ).all()
        assert workspaces == [response.json()["workspace"]["id"]]

    async def test_a_sign_in_that_has_ended_signs_in_again(
        self, session_factory
    ) -> None:
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.refresh_refuses = (400, "invalid_grant")
        workos.active = set()

        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 403
        detail = response.json()["detail"]
        assert detail["error"] == "directory_sign_in_required"
        assert detail["message"].startswith(
            SIGN_IN_ENDED.format(doing=CREATING_AN_ORGANIZATION)
        )
        assert detail["organization_id"] is None
        assert workos.created == []
        assert await _workspaces_created(session_factory, ada) == 0


class TestItsOneWorkspace:
    async def _created(self, session_factory) -> tuple[str, str, str]:
        ada, isid = await _signed_in_newcomer(session_factory)
        async with _client_on(
            _with(session_factory, _Accounts()), ada, None, isid
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})
        assert response.status_code == 201, response.text
        return ada, isid, response.json()["workspace"]["id"]

    async def test_no_workspace_is_added(self, session_factory) -> None:
        ada, _, workspace_id = await self._created(session_factory)

        async with _client(
            _with(session_factory, _Accounts()), ada, workspace_id
        ) as client:
            response = await client.post(
                "/organizations/current/workspaces", json={"name": "Another"}
            )

        assert response.status_code == 409
        assert response.json()["detail"] == LINKED_ORGANIZATION_REFUSAL

    async def test_it_is_not_deleted(self, session_factory) -> None:
        ada, _, workspace_id = await self._created(session_factory)

        async with _client(
            _with(session_factory, _Accounts()), ada, workspace_id
        ) as client:
            current = await client.get("/tenants/current")
            deleted = await client.request(
                "DELETE", f"/tenants/{workspace_id}", json={"name": "Default"}
            )

        # Not offered, and refused if asked.
        assert current.status_code == 200, current.text
        assert current.json()["can_delete"] is False
        assert deleted.status_code == 409
        assert deleted.json()["detail"] == LAST_OPEN_WORKSPACE

    async def test_the_session_offers_no_workspace_to_add(
        self, session_factory
    ) -> None:
        ada, _, workspace_id = await self._created(session_factory)

        async with _client(
            _session_with(session_factory, _Accounts()), ada, workspace_id
        ) as client:
            response = await client.get("/auth/session")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["tenant"]["organization_role"] == "org_admin"
        assert body["can_add_workspace"] is False
        assert body["organizations_in_directory"] is True


def _session_with(
    session_factory: async_sessionmaker[AsyncSession], workos: _Accounts
) -> FastAPI:
    """`/auth/session`, on a server whose organizations are created in
    WorkOS."""
    app = _session_app(session_factory, signup_mode="open")
    app.dependency_overrides[gw_deps.get_organization_directory] = _with(
        session_factory, workos
    ).dependency_overrides[gw_deps.get_organization_directory]
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING,
        gateway_signup_mode="open",
        gateway_max_workspaces_per_user=3,
        organizations_created_in_directory=True,
        trust_app_url="https://app.switchagents.ai",
        one_organization_one_workspace=False,
        invite_email_enabled=False,
        deployment_kind="self_hosted",
    )
    return app


class TestTheSessionOffersCreating:
    """Someone in no workspace is not offered creating while they are in a
    WorkOS organization that they didn't create and that Switch did not
    link."""

    async def _session(
        self, session_factory, user_id: str, workos: _Accounts
    ) -> dict[str, object]:
        async with _client(
            _session_with(session_factory, workos), user_id, None
        ) as client:
            response = await client.get("/auth/session")
        assert response.status_code == 200, response.text
        return response.json()

    async def test_to_someone_in_no_organization_there(self, session_factory) -> None:
        ada, _ = await _signed_in_newcomer(session_factory)

        body = await self._session(session_factory, ada, _Accounts())

        assert (body["can_create_workspace"], body["organizations_unreadable"]) == (
            True,
            False,
        )

    async def test_not_to_someone_already_in_one_there(self, session_factory) -> None:
        ada, _ = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.elsewhere = "org_SOMEONE_ELSES"

        body = await self._session(session_factory, ada, workos)

        assert (
            body["can_create_workspace"],
            body["organizations_unreadable"],
            body["in_unfollowed_organization"],
        ) == (False, False, True)

    async def test_not_while_their_organizations_cannot_be_read(
        self, session_factory
    ) -> None:
        """Onboarding offers trying again instead of telling them they're in
        no organization."""
        ada, _ = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.memberships_fail = True

        body = await self._session(session_factory, ada, workos)

        assert (body["can_create_workspace"], body["organizations_unreadable"]) == (
            False,
            True,
        )

    async def test_not_to_the_operator(self, session_factory) -> None:
        """Creating would refuse them (`OPERATOR_CANNOT_CREATE`)."""
        operator_id = await _operator(session_factory)

        body = await self._session(session_factory, operator_id, _Accounts())

        assert body["can_create_workspace"] is False

    async def test_to_a_member_of_a_linked_organization(self, session_factory) -> None:
        bob = await _member_of_a_linked_organization(session_factory)

        body = await self._session(session_factory, bob, _Accounts())

        assert body["state"] == "ready"
        assert body["can_create_workspace"] is True

    async def test_not_to_the_operator_in_a_workspace(self, session_factory) -> None:
        bob = await _member_of_a_linked_organization(session_factory)
        await _set_user(session_factory, bob, role="admin")

        body = await self._session(session_factory, bob, _Accounts())

        assert body["can_create_workspace"] is False

    async def test_not_to_a_member_when_sign_up_is_by_invitation(
        self, session_factory
    ) -> None:
        bob = await _member_of_a_linked_organization(session_factory)
        app = _session_with(session_factory, _Accounts())
        config = app.dependency_overrides[gw_deps.get_config]()
        app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
            **{**vars(config), "gateway_signup_mode": "invite_only"}
        )

        async with _client(app, bob, None) as client:
            body = (await client.get("/auth/session")).json()

        assert body["can_create_workspace"] is False

    async def test_not_to_a_member_who_created_one_with_one_per_person(
        self, session_factory
    ) -> None:
        bob = await _member_of_a_linked_organization(session_factory)
        await _set_user(session_factory, bob, organizations_created=1)

        async with _client(
            _capped(_session_with(session_factory, _Accounts())), bob, None
        ) as client:
            body = (await client.get("/auth/session")).json()

        assert body["can_create_workspace"] is False

    async def test_not_to_someone_in_a_workspace_who_created_one_there(
        self, session_factory
    ) -> None:
        """One made in either product counts. Sign-in records one made in
        Switch Trust."""
        bob = await _member_of_a_linked_organization(session_factory)
        await _set_user(
            session_factory, bob, created_directory_organization_id="org_THEIR_OWN"
        )

        body = await self._session(session_factory, bob, _Accounts())

        assert body["can_create_workspace"] is False

    async def test_to_a_creator_in_no_workspace(self, session_factory) -> None:
        """Their organization did not connect here. Creating connects it."""
        ada, _ = await _signed_in_newcomer(session_factory)
        await _set_user(
            session_factory, ada, created_directory_organization_id=WORKOS_ORGANIZATION
        )
        workos = _Accounts()
        workos.trust_creator = f"user_{ada}"

        body = await self._session(session_factory, ada, workos)

        assert (
            body["can_create_workspace"],
            body["in_unfollowed_organization"],
        ) == (True, False)


async def _member_of_a_linked_organization(
    session_factory: async_sessionmaker[AsyncSession],
) -> str:
    """A workspace member in a linked organization who is not an Org Admin."""
    ada, bob = _name("ada"), _name("bob")
    await _linked(
        session_factory, {ada: ("member", "org_admin"), bob: ("member", "member")}
    )
    return bob


async def _set_user(
    session_factory: async_sessionmaker[AsyncSession], user_id: str, **values: object
) -> None:
    async with session_factory() as session:
        user = await session.get(User, user_id)
        assert user is not None
        for column, value in values.items():
            setattr(user, column, value)
        await session.commit()


class TestInvitingThroughTheDirectory:
    async def test_an_org_admin_invites_and_the_directory_sends_it(
        self, session_factory
    ) -> None:
        workos = _Accounts()
        ada, isid = await _signed_in_newcomer(session_factory)
        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            created = await client.post("/organizations", json={"name": "Acme"})
        workspace_id = created.json()["workspace"]["id"]

        async with _client_on(
            _with(session_factory, workos), ada, workspace_id, isid
        ) as client:
            member = await client.post(
                "/organizations/current/invitations",
                json={"email": "  Dana@Example.com ", "role": "member"},
            )
            admin = await client.post(
                "/organizations/current/invitations",
                json={"email": "eve@example.com", "role": "org_admin"},
            )
            listed = await client.get("/organizations/current/invitations")
            resent = await client.post(
                "/organizations/current/invitations/invitation_1/resend"
            )
            revoked = await client.delete(
                "/organizations/current/invitations/invitation_2"
            )

        assert member.status_code == 201, member.text
        assert member.json()["email"] == "dana@example.com"
        assert member.json()["role"] == "member"
        assert admin.json()["role"] == "org_admin"
        # The e-mail's link comes back for the admin to share themselves.
        assert member.json()["accept_url"] == (
            "https://rooms.example.test/invite?invitation_token=tok1"
        )
        assert [i["accept_url"] for i in listed.json()] == [
            "https://rooms.example.test/invite?invitation_token=tok1",
            "https://rooms.example.test/invite?invitation_token=tok2",
        ]
        # A Member is invited as WorkOS's least role, an Org Admin as one.
        assert [i["role"] for i in workos.invitations] == ["viewer", "org_admin"]
        assert [i["email"] for i in listed.json()] == [
            "dana@example.com",
            "eve@example.com",
        ]
        assert (resent.status_code, revoked.status_code) == (204, 204)
        # Every call is made with the admin's token for the linked organization.
        assert {organization for _, _, organization in workos.invitation_calls} == {
            WORKOS_ORGANIZATION
        }
        assert [(method, path) for method, path, _ in workos.invitation_calls] == [
            ("POST", ""),
            ("POST", ""),
            ("GET", ""),
            ("POST", "/invitation_1/resend"),
            ("DELETE", "/invitation_2"),
        ]
        async with session_factory() as session:
            organization_id = created.json()["organization"]["id"]
            actions = list(
                await session.scalars(
                    select(OrganizationAuditEvent.action)
                    .where(
                        OrganizationAuditEvent.organization_id == organization_id,
                        OrganizationAuditEvent.target_type == "invitation",
                    )
                    .order_by(OrganizationAuditEvent.occurred_at)
                )
            )
        assert actions == [
            "organization.directory_invitation_sent",
            "organization.directory_invitation_sent",
            "organization.directory_invitation_resent",
            "organization.directory_invitation_revoked",
        ]

    async def test_an_organization_kept_here_invites_to_a_workspace_instead(
        self, session_factory
    ) -> None:
        ada = await _user(session_factory, "user")
        local = _app(session_factory)
        async with _client(local, ada, None) as client:
            created = await client.post("/organizations", json={"name": "Acme"})
        async with _client(local, ada, created.json()["workspace"]["id"]) as client:
            refused = await client.post(
                "/organizations/current/invitations",
                json={"email": "dana@example.com"},
            )

        assert refused.status_code == 409
        assert "invite people to one of its workspaces" in refused.json()["detail"]

    async def test_only_an_org_admin_invites(self, session_factory) -> None:
        workos = _Accounts()
        ada, isid = await _signed_in_newcomer(session_factory)
        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            created = await client.post("/organizations", json={"name": "Acme"})
        workspace_id = created.json()["workspace"]["id"]
        bob = await _user(session_factory, "user")
        async with tenant_session(session_factory, workspace_id) as session:
            await UserStore().add_membership(
                session,
                tenant_id=workspace_id,
                user_id=bob,
                role="member",
                organization_role="member",
            )
            await session.commit()

        async with _client(_with(session_factory, workos), bob, workspace_id) as client:
            refused = await client.post(
                "/organizations/current/invitations",
                json={"email": "dana@example.com"},
            )

        assert refused.status_code == 403
        assert workos.invitation_calls == []


class TestWhatIsRefused:
    async def test_an_invitation_id_that_is_not_one_never_reaches_the_service(
        self, session_factory
    ) -> None:
        """The id goes into auth-gateway's path with the admin's token: `..`
        would aim that token at another route."""
        workos = _Accounts()
        ada, isid = await _signed_in_newcomer(session_factory)
        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            created = await client.post("/organizations", json={"name": "Acme"})
        workspace_id = created.json()["workspace"]["id"]

        async with _client_on(
            _with(session_factory, workos), ada, workspace_id, isid
        ) as client:
            answers = [
                await client.delete("/organizations/current/invitations/..%2F.."),
                await client.post(
                    "/organizations/current/invitations/invitation_1%3Fx=1/resend"
                ),
                await client.delete("/organizations/current/invitations/not-an-id"),
            ]

        assert all(answer.status_code in (404, 422) for answer in answers), [
            answer.status_code for answer in answers
        ]
        assert workos.invitation_calls == []

    async def test_an_operator_does_not_create_one_for_someone_else(
        self, session_factory
    ) -> None:
        """The account service makes one per person, as theirs: one made with
        the operator's sign-in would be the operator's."""
        operator_id = await _operator(session_factory)
        isid = await _signed_in_through_workos(session_factory, operator_id)
        workos = _Accounts()

        async with _client_on(
            _with(session_factory, workos), operator_id, None, isid
        ) as client:
            refused = await client.post("/organizations", json={"name": "Acme"})

        assert refused.status_code == 409
        assert refused.json()["detail"] == OPERATOR_CANNOT_CREATE
        assert workos.created == []

    async def test_a_name_the_directory_chose_in_another_script_still_gets_a_slug(
        self, session_factory
    ) -> None:
        """The account answers with the one the creator made before, here
        named in Japanese: refusing its slug would refuse every retry."""
        ada, isid = await _signed_in_newcomer(session_factory)
        workos = _Accounts()
        workos.names["anyone"] = "株式会社"

        async with _client_on(
            _with(session_factory, workos), ada, None, isid
        ) as client:
            created = await client.post("/organizations", json={"name": "Acme"})

        assert created.status_code == 201, created.text
        organization = created.json()["organization"]
        assert organization["name"] == "株式会社"
        assert organization["slug"].startswith("organization")

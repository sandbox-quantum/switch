"""Every route that changes who is in an organization asks the directory.

Against Postgres, through the real routes, with a directory that records what
it is asked, can't be reached, or refuses. The directory is asked last, once
Switch's own checks have passed, so a change they refuse is never put to it,
and a change it does not make leaves Switch's rows as they were.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import ORGANIZATION_ADMIN_ROLE
from switch_core.bridges.agent.registration_bootstrap import (
    BOOTSTRAP_KEY_TYPE,
    BOOTSTRAP_OWNER_MARKER_META_KEY,
    SERVICE_ACCOUNT_REMOVAL_REFUSAL,
)
from switch_core.connections.broker import INTERNAL, ServiceError
from switch_core.db.models import (
    ApiKey,
    Invitation,
    OidcIdentity,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.db.stores.join_domain_store import JoinDomainStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import organizations
from switch_core.gateway.auth import LINKED_ORGANIZATION_REFUSAL
from switch_core.gateway.license_acceptance import current_license
from switch_core.organization_directory import (
    NO_DIRECTORY_CHANGE,
    AdminToken,
    CreatorToken,
    DirectoryError,
    DirectoryMembership,
    DirectoryOrganization,
    DirectoryRefusal,
    DirectoryUnavailable,
    MemberChange,
)
from tests.switch_core.gateway.test_organization_routes import (
    _KEYRING,
    _agent,
    _app,
    _client,
    _key_exists,
    _name,
    _personal_key,
    _second_workspace,
    _user,
    _workspace,
    _workspaces_created,
)
from tests.switch_core.test_workspace_creation import _add_is_blocked_by_lock

ISSUER = "https://sign-in.example.test"
UNREACHABLE = "The organization directory could not be reached."
NOT_ALLOWED = "The organization's plan allows no more members."
NOTHING_CHANGED = "Nothing was changed."


class _Directory:
    """Records what it is asked, in order, and fails every change with
    `failure` when one is given."""

    identity_issuer: str | None = None

    def __init__(self, failure: DirectoryError | None) -> None:
        self.failure = failure
        self.asked: list[tuple] = []

    async def prepare_change(
        self,
        organization: Organization,
        subject: str | None,
        role: str | None,
        admin_token: AdminToken | None,
    ) -> MemberChange:
        return NO_DIRECTORY_CHANGE

    def sends_changes_for(self, organization: Organization) -> bool:
        return True

    def _answer(self, *call: object) -> None:
        self.asked.append(call)
        if self.failure is not None:
            raise self.failure

    def keeps_any_organization(self) -> bool:
        return True

    def keeps_members_of(self, organization: Organization) -> bool:
        return True

    async def create_organization(
        self, creator: User, name: str, creator_token: CreatorToken
    ) -> DirectoryOrganization:
        self._answer("create", creator.id, name)
        return DirectoryOrganization(
            workos_organization_id="org_EXAMPLE",
            customer_id="customer-example",
            name=None,
        )

    async def discard_organization(self, organization: DirectoryOrganization) -> None:
        self._answer("discard", organization.workos_organization_id)

    async def memberships_at_sign_in(
        self, subject: str
    ) -> list[DirectoryMembership] | None:
        return []

    async def linkable_organization(
        self, workos_organization_id: str
    ) -> DirectoryOrganization | None:
        return None

    async def created_by(self, workos_organization_id: str) -> str | None:
        return None

    async def creator_role(
        self, organization: DirectoryOrganization, subject: str
    ) -> str | None:
        return ORGANIZATION_ADMIN_ROLE

    async def join(self, organization: Organization, user_id: str, role: str) -> None:
        self._answer("join", organization.id, user_id, role)

    async def set_role(
        self,
        organization: Organization,
        user_id: str,
        role: str,
        change: MemberChange,
    ) -> None:
        self._answer("set_role", organization.id, user_id, role)

    async def remove(
        self, organization: Organization, user_id: str, change: MemberChange
    ) -> None:
        self._answer("remove", organization.id, user_id)

    async def other_admins(
        self, organization: Organization, subject: str | None
    ) -> int | None:
        return None

    async def leave(self, organization: Organization, subject: str | None) -> None:
        self._answer("leave", organization.id, subject)


class _SignInWhileRemoving(_Directory):
    """When asked to remove someone, checks whether a sign-in at that moment
    would be blocked. This runs with their organization row locked, before
    their workspaces are left and the row is deleted."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], tenant_id: str
    ) -> None:
        super().__init__(None)
        self._session_factory = session_factory
        self._tenant_id = tenant_id
        self.sign_in_blocked: bool | None = None

    async def remove(
        self, organization: Organization, user_id: str, change: MemberChange
    ) -> None:
        self.sign_in_blocked = await _add_is_blocked_by_lock(
            self._session_factory, self._tenant_id, organization.id, user_id
        )
        await super().remove(organization, user_id, change)


class _JoinWhilePreparing(_Directory):
    """Adds `user_id` to `tenant_id` while the change is prepared. This runs
    after the first list of workspaces and before the removal takes its lock."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tenant_id: str,
        user_id: str,
    ) -> None:
        super().__init__(None)
        self._session_factory = session_factory
        self._tenant_id = tenant_id
        self._user_id = user_id

    async def prepare_change(
        self,
        organization: Organization,
        subject: str | None,
        role: str | None,
        access_token: str | None,
    ) -> MemberChange:
        async with tenant_session(self._session_factory, self._tenant_id) as session:
            session.add(
                TenantMember(
                    tenant_id=self._tenant_id, user_id=self._user_id, role="member"
                )
            )
            await session.commit()
        return NO_DIRECTORY_CHANGE


@pytest.fixture
def directory() -> _Directory:
    return _Directory(None)


@pytest.fixture
def unavailable() -> _Directory:
    return _Directory(DirectoryUnavailable(UNREACHABLE))


@pytest.fixture
def refusing() -> _Directory:
    return _Directory(DirectoryRefusal(NOT_ALLOWED))


def _with(
    session_factory: async_sessionmaker[AsyncSession], directory: _Directory
) -> FastAPI:
    app = _app(session_factory)
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: directory
    app.dependency_overrides[gw_deps.get_invitation_store] = lambda: InvitationStore()
    app.dependency_overrides[gw_deps.get_join_domain_store] = lambda: JoinDomainStore()
    return app


def _creating_with(
    session_factory: async_sessionmaker[AsyncSession], directory: _Directory
) -> FastAPI:
    """`_with`, on a server whose organizations are created in the
    directory, as one answering with a WorkOS organization is."""
    app = _with(session_factory, directory)
    directory.identity_issuer = ISSUER
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING,
        gateway_cookie_secure=False,
        gateway_tenant_choice_enabled=False,
        gateway_signup_mode="open",
        gateway_max_workspaces_per_user=3,
        organizations_created_in_directory=True,
        trust_app_url="https://app.switchagents.ai",
        one_organization_one_workspace=True,
        dashboard_base_url="https://rooms.example.test",
        hosted_agents_enabled=False,
    )
    return app


async def _creator(session_factory: async_sessionmaker[AsyncSession]) -> str:
    """Someone signed in through the directory who has accepted the license:
    who may create an organization there."""
    user_id = await _user(session_factory, "user")
    async with session_factory() as session:
        user = await session.get(User, user_id)
        assert user is not None
        await UserStore().record_license_acceptance(
            session, user, current_license().version
        )
        session.add(OidcIdentity(user_id=user_id, iss=ISSUER, sub=f"user_{user_id}"))
        await session.commit()
    return user_id


def _unavailable(response, outcome: str = NOTHING_CHANGED) -> None:
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == f"{UNREACHABLE} {outcome}"


async def _organization_of(session_factory, tenant_id: str) -> str:
    async with tenant_session(session_factory, tenant_id) as session:
        tenant = await session.get(Tenant, tenant_id)
    assert tenant is not None and tenant.organization_id is not None
    return tenant.organization_id


async def _role(session_factory, tenant_id: str, user_id: str) -> str | None:
    organization_id = await _organization_of(session_factory, tenant_id)
    async with tenant_session(session_factory, tenant_id) as session:
        member = await session.get(OrganizationMember, (organization_id, user_id))
    return None if member is None else member.role


async def _outsider(session_factory) -> str:
    """Someone signed in who belongs to no workspace of the organization."""
    return await _user(session_factory, "user")


class _FailingLifecycle:
    async def create_tenant(self, name: str, slug: str, organization_id: str):
        raise RuntimeError("provisioning failed")


class TestCreating:
    async def test_the_directory_records_it_first_and_its_ids_are_kept(
        self, session_factory, directory: _Directory
    ) -> None:
        ada = await _creator(session_factory)

        async with _client(
            _creating_with(session_factory, directory), ada, None
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 201, response.text
        assert directory.asked == [("create", ada, "Acme")]
        async with session_factory() as session:
            organization = await session.get(
                Organization, response.json()["organization"]["id"]
            )
        assert organization is not None
        assert organization.workos_organization_id == "org_EXAMPLE"
        assert organization.customer_id == "customer-example"

    async def test_an_unreachable_directory_creates_nothing_and_counts_nothing(
        self, session_factory, unavailable: _Directory
    ) -> None:
        ada = await _creator(session_factory)
        name = _name("Refused")

        async with _client(
            _creating_with(session_factory, unavailable), ada, None
        ) as client:
            response = await client.post("/organizations", json={"name": name})

        _unavailable(response)
        async with session_factory() as session:
            assert (
                await session.scalar(
                    select(Organization).where(Organization.name == name)
                )
                is None
            )
        assert await _workspaces_created(session_factory, ada) == 0

    async def test_a_refusal_by_its_own_rules_is_409(
        self, session_factory, refusing: _Directory
    ) -> None:
        ada = await _creator(session_factory)

        async with _client(
            _creating_with(session_factory, refusing), ada, None
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 409, response.text
        assert response.json()["detail"] == f"{NOT_ALLOWED} {NOTHING_CHANGED}"

    async def test_one_whose_workspace_cannot_be_made_opens_next_time(
        self, session_factory, directory: _Directory
    ) -> None:
        """The directory keeps what it made either way, so the organization
        linked to it is kept too, with its creator, and nothing is
        discarded: creating it again opens it with its workspace."""
        ada = await _creator(session_factory)
        failing = _creating_with(session_factory, directory)
        failing.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: (
            _FailingLifecycle()
        )

        async with _client(failing, ada, None) as client:
            with pytest.raises(RuntimeError, match="provisioning failed"):
                await client.post("/organizations", json={"name": "Acme"})
        async with _client(
            _creating_with(session_factory, directory), ada, None
        ) as client:
            again = await client.post("/organizations", json={"name": "Acme"})

        assert again.status_code == 201, again.text
        assert directory.asked == [("create", ada, "Acme"), ("create", ada, "Acme")]
        async with session_factory() as session:
            organizations = (
                await session.scalars(
                    select(Organization.id).where(
                        Organization.workos_organization_id == "org_EXAMPLE"
                    )
                )
            ).all()
        assert organizations == [again.json()["organization"]["id"]]
        assert again.json()["workspace"]["name"] == "Default"

    async def test_switch_s_own_organization_is_discarded_when_it_cannot_be_made(
        self, session_factory
    ) -> None:
        """One the directory keeps nothing for is taken back from it whole."""

        class _Unlinked(_Directory):
            async def create_organization(
                self, creator: User, name: str, creator_token: CreatorToken
            ) -> DirectoryOrganization:
                self._answer("create", creator.id, name)
                return DirectoryOrganization(
                    workos_organization_id=None, customer_id=None, name=None
                )

        directory = _Unlinked(None)
        ada = await _user(session_factory, "user")
        app = _with(session_factory, directory)
        app.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: (
            _FailingLifecycle()
        )

        async with _client(app, ada, None) as client:
            with pytest.raises(RuntimeError, match="provisioning failed"):
                await client.post("/organizations", json={"name": "Acme"})

        assert directory.asked == [("create", ada, "Acme"), ("discard", None)]

    async def test_nothing_is_locked_while_the_directory_is_asked(
        self, session_factory
    ) -> None:
        """The directory can take a minute: the caller's row is locked only
        once it has answered, so another request of theirs is not refused
        meanwhile, and no connection waits idle on it."""
        ada = await _creator(session_factory)
        locked_meanwhile: list[bool] = []

        class _Slow(_Directory):
            async def create_organization(
                self, creator: User, name: str, creator_token: CreatorToken
            ) -> DirectoryOrganization:
                async with session_factory() as other:
                    try:
                        await other.execute(
                            select(User)
                            .where(User.id == ada)
                            .with_for_update(key_share=True, nowait=True)
                        )
                    except DBAPIError:
                        locked_meanwhile.append(True)
                    else:
                        locked_meanwhile.append(False)
                    await other.rollback()
                return await super().create_organization(creator, name, creator_token)

        async with _client(
            _creating_with(session_factory, _Slow(None)), ada, None
        ) as client:
            response = await client.post("/organizations", json={"name": "Acme"})

        assert response.status_code == 201, response.text
        assert locked_meanwhile == [False]
        assert await _workspaces_created(session_factory, ada) == 1

    async def test_an_unusable_name_is_refused_before_the_directory_is_asked(
        self, session_factory, directory: _Directory
    ) -> None:
        ada = await _creator(session_factory)

        async with _client(
            _creating_with(session_factory, directory), ada, None
        ) as client:
            response = await client.post("/organizations", json={"name": "!!!"})

        assert response.status_code == 400
        assert directory.asked == []


async def _invitation(session_factory, tenant_id: str, inviter: str) -> str:
    async with tenant_session(session_factory, tenant_id) as session:
        _invitation, token = await InvitationStore().create(
            session,
            role="member",
            email=None,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            uses_remaining=1,
            created_by=inviter,
        )
        await session.commit()
    return token


class TestJoining:
    """A workspace invitation or join domain made before the organization was
    linked lets nobody in: the directory is not asked, and nothing is spent."""

    async def test_accepting_an_invitation_is_refused_before_asking(
        self, session_factory, directory: _Directory
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        token = await _invitation(session_factory, tenant_id, ada)
        bob = await _outsider(session_factory)

        async with _client(_with(session_factory, directory), bob, None) as client:
            response = await client.post("/invitations/accept", json={"token": token})

        assert response.status_code == 409, response.text
        assert response.json()["detail"] == LINKED_ORGANIZATION_REFUSAL
        assert directory.asked == []
        assert await _role(session_factory, tenant_id, bob) is None
        async with tenant_session(session_factory, tenant_id) as session:
            invitation = await session.scalar(select(Invitation))
        assert invitation is not None and invitation.uses_remaining == 1

    async def test_joining_by_domain_is_refused_before_asking(
        self, session_factory, directory: _Directory
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})
        async with tenant_session(session_factory, tenant_id) as session:
            await JoinDomainStore().add(
                session, domain="example.invalid", created_by=ada
            )
            await session.commit()
        bob = await _outsider(session_factory)

        async with _client(_with(session_factory, directory), bob, None) as client:
            joined = await client.post(f"/joinable-tenants/{tenant_id}/join")

        assert joined.status_code == 409, joined.text
        assert joined.json()["detail"] == LINKED_ORGANIZATION_REFUSAL
        assert directory.asked == []
        assert await _role(session_factory, tenant_id, bob) is None


class TestChangingRoles:
    async def test_the_directory_is_asked_for_a_change_of_role(
        self, session_factory, directory: _Directory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            granted = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )
            unchanged = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "org_admin"}
            )

        assert granted.status_code == 200, granted.text
        assert unchanged.status_code == 200, unchanged.text
        organization_id = await _organization_of(session_factory, tenant_id)
        # The second asked for the role bob already had: nothing to ask.
        assert directory.asked == [("set_role", organization_id, bob, "org_admin")]

    async def test_a_failed_demotion_says_what_was_already_taken_away(
        self, session_factory, unavailable: _Directory
    ) -> None:
        """Ending what an admin held through the organization is a check that
        can refuse (agents they own there), so it runs before the directory
        is asked, and a directory that then fails doesn't give it back."""
        ada, bob = _name("ada"), _name("bob")
        first = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "org_admin")}
        )
        second = await _second_workspace(session_factory, first)
        key = await _personal_key(session_factory, second, bob)

        async with _client(_with(session_factory, unavailable), ada, first) as client:
            response = await client.patch(
                f"/organizations/current/members/{bob}", json={"role": "member"}
            )

        _unavailable(
            response,
            "They're still in the organization, but their access to workspaces "
            "as an organization admin has already ended.",
        )
        assert await _role(session_factory, first, bob) == "org_admin"
        assert not await _key_exists(session_factory, key)

    async def test_two_admins_demoting_each_other_at_once_ask_once(
        self, session_factory, directory: _Directory
    ) -> None:
        """The lock decides which demotion stands before the directory is
        asked, so the directory is never asked to demote both."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("admin", "org_admin")}
        )
        app = _with(session_factory, directory)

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

        first, second = sorted(response.status_code for response in responses)
        assert first == 200 and second in (403, 409)
        assert [call[0] for call in directory.asked] == ["set_role"]

    async def test_demoting_the_last_org_admin_is_refused_before_asking(
        self, session_factory, directory: _Directory
    ) -> None:
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.patch(
                f"/organizations/current/members/{ada}", json={"role": "member"}
            )

        assert response.status_code == 409
        assert directory.asked == []


class TestRemoving:
    async def _bob_in_no_workspace(self, session_factory) -> tuple[str, str, str]:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        async with tenant_session(session_factory, tenant_id) as session:
            await session.delete(await session.get(TenantMember, (tenant_id, bob)))
            await session.commit()
        return ada, bob, tenant_id

    async def test_the_directory_is_asked_to_remove_them(
        self, session_factory, directory: _Directory
    ) -> None:
        ada, bob, tenant_id = await self._bob_in_no_workspace(session_factory)

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 200, response.text
        organization_id = await _organization_of(session_factory, tenant_id)
        assert directory.asked == [("remove", organization_id, bob)]
        assert await _role(session_factory, tenant_id, bob) is None

    async def test_a_failed_removal_keeps_them(
        self, session_factory, unavailable: _Directory
    ) -> None:
        ada, bob, tenant_id = await self._bob_in_no_workspace(session_factory)

        async with _client(
            _with(session_factory, unavailable), ada, tenant_id
        ) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        _unavailable(response)
        assert await _role(session_factory, tenant_id, bob) == "member"

    async def test_their_workspace_memberships_go_with_them(
        self, session_factory, directory: _Directory
    ) -> None:
        """Each member of a linked organization is in its workspace because
        they are in the organization, so leaving one leaves the other."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 200, response.text
        organization_id = await _organization_of(session_factory, tenant_id)
        assert directory.asked == [("remove", organization_id, bob)]
        assert await _role(session_factory, tenant_id, bob) is None
        async with tenant_session(session_factory, tenant_id) as session:
            assert await session.get(TenantMember, (tenant_id, bob)) is None

    async def test_a_failed_removal_leaves_their_workspaces_too(
        self, session_factory, unavailable: _Directory
    ) -> None:
        """The directory is asked before anything is taken away: someone it
        still lists would be added back to its workspaces at their next
        sign-in anyway."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async with _client(
            _with(session_factory, unavailable), ada, tenant_id
        ) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        _unavailable(response)
        assert await _role(session_factory, tenant_id, bob) == "member"
        async with tenant_session(session_factory, tenant_id) as session:
            assert await session.get(TenantMember, (tenant_id, bob)) is not None

    async def test_workspaces_not_left_after_the_directory_removed_them_are_said(
        self,
        session_factory,
        directory: _Directory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The mirror finishes it once the directory no longer lists them."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )

        async def failing(*args: object, **kwargs: object) -> None:
            raise ServiceError(
                502, INTERNAL, "A connection could not be revoked.", retryable=True
            )

        monkeypatch.setattr(organizations, "remove_membership", failing)

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 502, response.text
        assert response.json()["detail"] == (
            "A connection could not be revoked. They've been removed from the "
            "organization in its account, and Switch finishes taking them out of "
            "its workspaces shortly."
        )
        organization_id = await _organization_of(session_factory, tenant_id)
        assert directory.asked == [("remove", organization_id, bob)]

    async def test_an_agent_made_during_the_removal_keeps_its_key(
        self, session_factory
    ) -> None:
        """Owning agents is refused before the directory is asked; one made
        while it answers keeps the key it signs in with, and is warned of."""
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        personal = await _personal_key(session_factory, tenant_id, bob)
        made: list[str] = []

        class _AgentMeanwhile(_Directory):
            async def remove(
                self, organization: Organization, user_id: str, change: MemberChange
            ) -> None:
                made.append(await _agent(session_factory, tenant_id, user_id))
                await super().remove(organization, user_id, change)

        async with _client(
            _with(session_factory, _AgentMeanwhile(None)), ada, tenant_id
        ) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 200, response.text
        assert "they own agents here" in response.json()["warning"]
        async with tenant_session(session_factory, tenant_id) as session:
            assert await session.get(TenantMember, (tenant_id, bob)) is None
        assert not await _key_exists(session_factory, personal)
        async with session_factory() as session:
            agent_keys = (
                await session.scalars(
                    select(ApiKey.key_hash).where(
                        ApiKey.user_id == bob, ApiKey.type == "agent"
                    )
                )
            ).all()
        assert len(agent_keys) == 1

    async def test_a_sign_in_during_the_removal_gives_no_workspace_back(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        directory = _SignInWhileRemoving(session_factory, tenant_id)

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 200, response.text
        assert directory.sign_in_blocked is True
        async with tenant_session(session_factory, tenant_id) as session:
            assert await session.get(TenantMember, (tenant_id, bob)) is None

    async def test_a_workspace_joined_after_the_first_list_is_left_too(
        self, session_factory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        second = await _second_workspace(session_factory, tenant_id)
        directory = _JoinWhilePreparing(session_factory, second, bob)

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 200, response.text
        for workspace in (tenant_id, second):
            async with tenant_session(session_factory, workspace) as session:
                assert await session.get(TenantMember, (workspace, bob)) is None

    async def test_someone_owning_agents_in_a_workspace_is_refused_before_asking(
        self, session_factory, directory: _Directory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
        )
        await _agent(session_factory, tenant_id, bob)

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 409
        assert response.json()["detail"]["error"] == "owns_agents"
        assert directory.asked == []
        async with tenant_session(session_factory, tenant_id) as session:
            assert await session.get(TenantMember, (tenant_id, bob)) is not None

    async def test_the_service_account_is_refused_where_the_shared_token_adds_agents(
        self, session_factory, directory: _Directory
    ) -> None:
        ada, robot = _name("ada"), _name("robot")
        tenant_id = await _workspace(
            session_factory, {ada: ("admin", "org_admin"), robot: ("member", "member")}
        )
        async with session_factory() as session:
            account = await session.get(User, robot)
            assert account is not None
            account.metadata_ = {BOOTSTRAP_OWNER_MARKER_META_KEY: True}
            session.add(
                ApiKey(
                    tenant_id=tenant_id,
                    user_id=ada,
                    key_hash=f"bootstrap-{tenant_id}",
                    encrypted_key="unused-in-tests",
                    label="bootstrap",
                    type=BOOTSTRAP_KEY_TYPE,
                )
            )
            await session.commit()

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{robot}")

        assert response.status_code == 409
        assert response.json()["detail"] == SERVICE_ACCOUNT_REMOVAL_REFUSAL
        assert directory.asked == []
        async with tenant_session(session_factory, tenant_id) as session:
            assert await session.get(TenantMember, (tenant_id, robot)) is not None

    async def test_the_last_admin_of_a_workspace_is_refused_before_asking(
        self, session_factory, directory: _Directory
    ) -> None:
        ada, bob = _name("ada"), _name("bob")
        tenant_id = await _workspace(
            session_factory, {ada: ("member", "org_admin"), bob: ("admin", "member")}
        )

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.delete(f"/organizations/current/members/{bob}")

        assert response.status_code == 409
        assert "last admin" in response.json()["detail"]
        assert directory.asked == []


class TestTheCurrentOrganization:
    async def test_says_when_the_directory_keeps_its_members(
        self, session_factory, directory: _Directory
    ) -> None:
        """So the dashboard can say where people are added and made Org Admin."""
        ada = _name("ada")
        tenant_id = await _workspace(session_factory, {ada: ("admin", "org_admin")})

        async with _client(_with(session_factory, directory), ada, tenant_id) as client:
            response = await client.get("/organizations/current")

        assert response.status_code == 200, response.text
        assert response.json()["members_from_directory"] is True


class _OneWayDirectory(_Directory):
    """Keeps the organization's members, and takes no change made from Switch:
    a linked organization with no WorkOS members service."""

    def sends_changes_for(self, organization: Organization) -> bool:
        return False


async def test_nobody_is_offered_org_admin_where_the_directory_takes_no_changes(
    session_factory,
) -> None:
    ada, bob = _name("ada"), _name("bob")
    tenant_id = await _workspace(
        session_factory, {ada: ("admin", "org_admin"), bob: ("member", "member")}
    )
    directory = _OneWayDirectory(None)

    async with _client(_with(session_factory, directory), ada, tenant_id) as client:
        response = await client.get("/organizations/current/members")

    assert response.status_code == 200, response.text
    [row] = [row for row in response.json() if row["user_id"] == bob]
    assert (row["can_change_role"], row["can_grant_org_admin"]) == (True, False)

"""Deleting your own account with the organizations only you are in
(DELETE /auth/me with `delete_organizations`), and leaving at WorkOS the
organizations other people keep.

Against a real database, with the fakes the reset and purge tests use for
what reaches outside it, and WorkOS faked at the HTTP level.
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    CloudMachine,
    MachineWorkspace,
    MessagingInstall,
    OidcIdentity,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from tests.switch_core.accounts.test_account_deletion import outside_switch
from tests.switch_core.accounts.test_organization_purge import ISSUER
from tests.switch_core.accounts.test_workos_offboarding import FakeWorkOS
from tests.switch_core.gateway.test_reset_test_account import (
    _app,
    _box,
    _client,
    _removal_runs,
    _scaler_stops,
    _shared_organization,
    _solo_workspace,
)


async def _slack(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, user_id: str
) -> None:
    async with tenant_session(session_factory, tenant_id) as session:
        session.add(
            MessagingInstall(
                tenant_id=tenant_id,
                platform="slack",
                external_workspace_id=f"T-{tenant_id}",
                scopes="chat:write",
                status="active",
                installed_by_user_id=user_id,
            )
        )
        await session.commit()


async def _at_workos(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    organization_id: str,
    workos_user: str,
    workos_organization: str,
) -> None:
    async with session_factory() as session:
        organization = await session.get(Organization, organization_id)
        assert organization is not None
        organization.workos_organization_id = workos_organization
        if (
            await session.scalar(
                select(OidcIdentity.id).where(OidcIdentity.user_id == user_id)
            )
            is None
        ):
            session.add(OidcIdentity(user_id=user_id, iss=ISSUER, sub=workos_user))
        await session.commit()


async def test_the_check_names_the_organization_and_what_each_choice_refuses(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, organization_id = await _solo_workspace(session_factory)
    await _slack(session_factory, solo, user_id)
    app, _, _ = _app(session_factory, enabled=False)
    async with _client(app, user_id, email, solo) as client:
        response = await client.get("/auth/me/deletion")

    assert response.status_code == 200, response.text
    found = response.json()
    assert found["organizations"] == [
        {"id": organization_id, "name": "Solo Org", "workspaces": ["Solo"]}
    ]
    # Kept, the workspace would be left connected to Slack for no one; deleted
    # with the organization, the purge disconnects it.
    assert "Disconnect it first" in found["refusal"]
    assert found["refusal_with_organizations"] is None


async def test_deleting_with_the_organization_purges_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, organization_id = await _solo_workspace(session_factory)
    await _slack(session_factory, solo, user_id)
    app, installer, _ = _app(session_factory, enabled=False)
    async with _client(app, user_id, email, solo) as client:
        response = await client.request(
            "DELETE",
            "/auth/me?progress=1",
            json={"email": email, "delete_organizations": True},
        )

    assert response.status_code == 200, response.text
    assert response.json()["finished"] is True
    assert installer.released == [f"T-{solo}"]
    async with session_factory() as session:
        assert await session.get(User, user_id) is None
        assert await session.get(Tenant, solo) is None
        assert await session.get(Organization, organization_id) is None


async def test_deleting_without_it_keeps_the_organization(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, organization_id = await _solo_workspace(session_factory)
    app, _, _ = _app(session_factory, enabled=False)
    async with _client(app, user_id, email, solo) as client:
        response = await client.request(
            "DELETE",
            "/auth/me?progress=1",
            json={"email": email, "delete_organizations": False},
        )

    assert response.status_code == 200, response.text
    async with session_factory() as session:
        assert await session.get(User, user_id) is None
        assert await session.get(Organization, organization_id) is not None


async def test_an_older_client_keeps_the_organization(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, organization_id = await _solo_workspace(session_factory)
    app, _, _ = _app(session_factory, enabled=False)
    async with _client(app, user_id, email, solo) as client:
        response = await client.request("DELETE", "/auth/me", json={"email": email})

    assert response.status_code == 200, response.text
    async with session_factory() as session:
        assert await session.get(Organization, organization_id) is not None


async def test_an_organization_others_are_in_is_never_offered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, mine, organization_id = await _shared_organization(session_factory)
    app, _, _ = _app(session_factory, enabled=False)
    async with _client(app, user_id, email, mine) as client:
        checked = await client.get("/auth/me/deletion")
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": email, "delete_organizations": True}
        )

    assert checked.json()["organizations"] == []
    assert deleted.status_code == 200, deleted.text
    async with session_factory() as session:
        assert await session.get(User, user_id) is None
        assert await session.get(Organization, organization_id) is not None
        assert not await session.scalar(
            select(OrganizationMember.user_id).where(
                OrganizationMember.user_id == user_id
            )
        )


async def test_the_organization_holding_the_default_workspace_is_never_offered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, organization_id = await _solo_workspace(session_factory)
    # Alone in the default workspace's organization too: it still can't go.
    async with session_factory() as session:
        default = await session.get(Tenant, TENANT_ZERO_ID)
        assert default is not None and default.organization_id is not None
        session.add(
            TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user_id, role="admin")
        )
        session.add(
            OrganizationMember(
                organization_id=default.organization_id,
                user_id=user_id,
                role="org_admin",
            )
        )
        await session.commit()
    app, _, _ = _app(session_factory, enabled=False)
    async with _client(app, user_id, email, solo) as client:
        response = await client.get("/auth/me/deletion")

    assert response.status_code == 200, response.text
    assert response.json()["organizations"] == [
        {"id": organization_id, "name": "Solo Org", "workspaces": ["Solo"]}
    ]


async def _own_and_shared(
    session_factory: async_sessionmaker[AsyncSession], workos: FakeWorkOS
) -> tuple[str, str, str, str, str]:
    """A person with an organization of their own who is also in someone
    else's, both at WorkOS. Returns their id, email, own workspace, own
    organization and the other organization."""
    user_id, email, solo, own = await _solo_workspace(session_factory)
    _, _, _, shared = await _shared_organization(session_factory)
    async with session_factory() as session:
        session.add(
            OrganizationMember(organization_id=shared, user_id=user_id, role="member")
        )
        await session.commit()
    await _at_workos(session_factory, user_id, own, "user_me", "org_mine")
    await _at_workos(session_factory, user_id, shared, "user_me", "org_theirs")
    workos.member("om_mine", "user_me", "org_mine")
    workos.member("om_theirs", "user_me", "org_theirs")
    workos.member("om_colleague", "user_colleague", "org_theirs")
    return user_id, email, solo, own, shared


async def test_at_workos_it_leaves_their_organization_and_deletes_its_own(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    workos = FakeWorkOS()
    user_id, email, solo, own, shared = await _own_and_shared(session_factory, workos)
    app, _, _ = _app(session_factory, enabled=False)
    app.state.outside_switch = outside_switch(
        session_factory, workos=workos.client(), sign_in_issuer=ISSUER
    )
    async with _client(app, user_id, email, solo) as client:
        response = await client.request(
            "DELETE", "/auth/me", json={"email": email, "delete_organizations": True}
        )

    assert response.status_code == 200, response.text
    assert workos.organizations == {"org_theirs"}
    assert workos.users == {"user_colleague"}
    assert set(workos.memberships) == {"om_colleague"}
    async with session_factory() as session:
        assert await session.get(Organization, own) is None
        assert await session.get(Organization, shared) is not None


async def test_at_workos_a_kept_organization_keeps_its_membership_and_user(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    workos = FakeWorkOS()
    user_id, email, solo, own, _ = await _own_and_shared(session_factory, workos)
    app, _, _ = _app(session_factory, enabled=False)
    app.state.outside_switch = outside_switch(
        session_factory, workos=workos.client(), sign_in_issuer=ISSUER
    )
    async with _client(app, user_id, email, solo) as client:
        response = await client.request(
            "DELETE", "/auth/me", json={"email": email, "delete_organizations": False}
        )

    assert response.status_code == 200, response.text
    assert workos.organizations == {"org_mine", "org_theirs"}
    assert set(workos.memberships) == {"om_mine", "om_colleague"}
    assert "user_me" in workos.users
    async with session_factory() as session:
        assert await session.get(Organization, own) is not None


async def test_a_box_in_its_own_organization_goes_with_it_beside_another_organization(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The box serves a workspace the purge takes, not one the account is
    left in: still the account's own, and torn down like any other."""
    workos = FakeWorkOS()
    user_id, email, solo, own, shared = await _own_and_shared(session_factory, workos)
    machine_id = await _box(session_factory, solo, user_id)
    app, _, _ = _app(session_factory, enabled=False)
    body = {"email": email, "delete_organizations": True}
    async with _client(app, user_id, email, solo) as client:
        checked = await client.get("/auth/me/deletion")
        assert checked.json()["refusal_with_organizations"] is None
        waiting = await client.request("DELETE", "/auth/me?progress=1", json=body)
        assert waiting.json()["finished"] is False
        await _scaler_stops(session_factory, machine_id)
        await _removal_runs(session_factory, machine_id)
        done = await client.request("DELETE", "/auth/me?progress=1", json=body)

    assert done.status_code == 200, done.text
    assert done.json()["finished"] is True
    async with session_factory() as session:
        assert await session.get(User, user_id) is None
        assert await session.get(Organization, own) is None
        assert await session.get(Organization, shared) is not None


async def test_a_box_whose_workspace_is_already_gone_goes_with_the_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A box can outlive its workspace: one purged while its owner's account
    was kept, by a release that only took the box off it. It is the owner's
    alone, so it neither refuses the deletion nor outlives the account."""
    user_id, email, solo, own = await _solo_workspace(session_factory)
    gone = f"gone-{solo}"
    async with session_factory() as session:
        session.add(Tenant(id=gone, slug=gone, name=gone, organization_id=own))
        await session.commit()
    machine_id = await _box(session_factory, gone, user_id)
    async with tenant_session(session_factory, gone) as session:
        await session.execute(
            delete(MachineWorkspace).where(MachineWorkspace.machine_id == machine_id)
        )
        await session.execute(delete(Tenant).where(Tenant.id == gone))
        await session.commit()
    app, _, _ = _app(session_factory, enabled=False)
    body = {"email": email, "delete_organizations": True}
    async with _client(app, user_id, email, solo) as client:
        checked = await client.get("/auth/me/deletion")
        assert checked.json()["refusal_with_organizations"] is None
        assert checked.json()["refusal"] is None
        waiting = await client.request("DELETE", "/auth/me?progress=1", json=body)
        assert waiting.status_code == 200, waiting.text
        assert waiting.json()["finished"] is False
        await _scaler_stops(session_factory, machine_id)
        await _removal_runs(session_factory, machine_id)
        done = await client.request("DELETE", "/auth/me?progress=1", json=body)

    assert done.status_code == 200, done.text
    assert done.json()["finished"] is True
    async with session_factory() as session:
        assert await session.get(User, user_id) is None
        assert await session.get(Organization, own) is None
        assert await session.get(CloudMachine, machine_id) is None

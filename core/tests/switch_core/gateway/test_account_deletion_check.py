"""Asking whether your own account can be deleted (GET /auth/me/deletion).

Against a real database, with the services `test_account_deletion.py` fakes:
the check runs the refusals `DELETE /auth/me` runs, and must answer with the
same sentence the deletion would refuse with, and change nothing.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.deletion import AccountDeletion, AccountDeletionRefused
from switch_core.connections.broker import get_service_broker
from switch_core.db.models import TENANT_ZERO_ID, CloudMachine, OrganizationMember, User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.identity_session_store import IdentitySessionStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.template_store import TemplateStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import auth_routes
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.auth_routes import router
from switch_core.gateway.identity_sessions import IdentitySessions
from switch_core.gateway.invite_mail import InviteMailer
from switch_core.workos_authkit import AuthKitUnavailable
from tests.conftest import TEST_KEYRING
from tests.switch_core.accounts.test_account_deletion import (
    ADMIN_EMAIL,
    _deletion,
    _SignInFlows,
)
from tests.switch_core.gateway.test_identity_session_check import _AuthKitSignOut
from tests.switch_core.gateway.test_organization_admin_notices import (
    SentAfter,
    WatchedMailer,
)
from tests.switch_core.gateway.test_tenant_api_routes import _make_member
from tests.switch_core.pool_checkouts import PoolCheckouts
from tests.telemetry_records import recording_telemetry


def _app(
    session_factory: async_sessionmaker[AsyncSession],
    mailer: InviteMailer | None = None,
) -> FastAPI:
    deletion, _, _ = _deletion(session_factory, mailer)

    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(router)
    app.state.sign_in_flows = _SignInFlows()
    app.state.identity_sessions = IdentitySessions(session_factory, None, TEST_KEYRING)
    app.state.organization_purge = deletion.machines
    overrides = app.dependency_overrides
    overrides[gw_deps.get_session] = _session_dep
    overrides[gw_deps.get_system_session] = _session_dep
    overrides[gw_deps.get_session_factory] = lambda: session_factory
    overrides[gw_deps.get_user_store] = lambda: UserStore()
    overrides[gw_deps.get_organization_store] = lambda: OrganizationStore()
    overrides[gw_deps.get_agent_store] = lambda: AgentStore()
    overrides[gw_deps.get_api_key_store] = lambda: ApiKeyStore()
    overrides[gw_deps.get_template_store] = lambda: TemplateStore()
    overrides[gw_deps.get_protocol] = lambda: deletion.protocol
    overrides[gw_deps.get_resource_service] = lambda: deletion.resources
    overrides[gw_deps.get_room_service] = lambda: deletion.rooms
    overrides[get_service_broker] = lambda: deletion.broker
    overrides[gw_deps.get_client_lifecycle] = lambda: deletion.clients
    overrides[gw_deps.get_organization_admin_notices] = lambda: deletion.admin_notices
    overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=TEST_KEYRING,
        gateway_cookie_secure=False,
        gateway_admin_email=ADMIN_EMAIL,
        gateway_tenant_choice_enabled=False,
        dashboard_base_url="https://switch.example.test",
    )
    return app


def _client(app: Any, user_id: str, email: str) -> httpx.AsyncClient:
    token = create_jwt(
        user_id,
        email,
        "user",
        TEST_KEYRING,
        TENANT_ZERO_ID,
        session_version=0,
        session_id=secrets.token_urlsafe(16),
        identity_session=None,
        auth_time=datetime.now(UTC),
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={"switch_auth": token},
    )


async def _people(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str]:
    """The server's administrator account, and a member beside it."""
    operator = await _make_member(
        session_factory,
        name="operator",
        tenant_id=TENANT_ZERO_ID,
        role="admin",
        email=ADMIN_EMAIL,
        user_role="admin",
    )
    member = await _make_member(
        session_factory, name="leaving", tenant_id=TENANT_ZERO_ID, role="member"
    )
    return operator, member


async def test_a_member_beside_another_admin_may_delete_and_nothing_changes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, member = await _people(session_factory)
    async with _client(
        _app(session_factory), member, "leaving@example.invalid"
    ) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "refusal": None,
        "machine": None,
        "machines": 0,
        "moved_recently": False,
    }
    async with session_factory() as session:
        assert await session.get(User, member) is not None


async def test_the_only_admin_of_a_shared_workspace_is_told_what_the_deletion_says(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _make_member(
        session_factory, name="colleague", tenant_id=TENANT_ZERO_ID, role="member"
    )
    only_admin = await _make_member(
        session_factory, name="only-admin", tenant_id=TENANT_ZERO_ID, role="admin"
    )
    async with _client(
        _app(session_factory), only_admin, "only-admin@example.invalid"
    ) as client:
        checked = await client.get("/auth/me/deletion")
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "only-admin@example.invalid"}
        )
    assert checked.status_code == 200, checked.text
    refusal = checked.json()["refusal"]
    assert refusal is not None and "only admin" in refusal
    assert deleted.status_code == 409, deleted.text
    assert deleted.json()["detail"] == refusal


async def test_the_only_org_admin_is_told_while_others_are_in_the_organization(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_admin = await _make_member(
        session_factory, name="org-admin", tenant_id=TENANT_ZERO_ID, role="admin"
    )
    # Another workspace admin, so only the organization's rule refuses.
    colleague = await _make_member(
        session_factory, name="colleague", tenant_id=TENANT_ZERO_ID, role="admin"
    )
    async with session_factory() as session:
        session.add_all(
            [
                OrganizationMember(
                    organization_id=TENANT_ZERO_ID, user_id=org_admin, role="org_admin"
                ),
                OrganizationMember(
                    organization_id=TENANT_ZERO_ID, user_id=colleague, role="member"
                ),
            ]
        )
        await session.commit()
    async with _client(
        _app(session_factory), org_admin, "org-admin@example.invalid"
    ) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    refusal = response.json()["refusal"]
    assert refusal is not None and "only organization admin" in refusal


async def test_an_account_with_a_cloud_machine_is_not_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, member = await _people(session_factory)
    async with session_factory() as session:
        session.add(
            CloudMachine(
                id=uuid.uuid4().hex,
                owner_id=member,
                state="ready",
                active_at=datetime.now(UTC),
            )
        )
        await session.commit()
    async with _client(
        _app(session_factory), member, "leaving@example.invalid"
    ) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    # Not refused: the deletion tears the machine down first.
    assert response.json()["refusal"] is None


async def test_the_operators_account_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    operator, _ = await _people(session_factory)
    async with _client(_app(session_factory), operator, ADMIN_EMAIL) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    refusal = response.json()["refusal"]
    assert refusal is not None and "administrator account" in refusal


async def test_deleting_an_org_admin_emails_after_the_response_holding_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    pool_checkouts: PoolCheckouts,
) -> None:
    """The organization's other admins are e-mailed once the account is gone
    and the response has been sent, with no connection held while the relay
    is talked to. The person who deleted their own account is not."""
    leaving = await _make_member(
        session_factory, name="leaving-admin", tenant_id=TENANT_ZERO_ID, role="member"
    )
    staying = await _make_member(
        session_factory, name="staying-admin", tenant_id=TENANT_ZERO_ID, role="admin"
    )
    async with session_factory() as session:
        session.add_all(
            [
                OrganizationMember(
                    organization_id=TENANT_ZERO_ID, user_id=user_id, role="org_admin"
                )
                for user_id in (leaving, staying)
            ]
        )
        await session.commit()
    response = SentAfter()
    mailer = WatchedMailer(response, pool_checkouts)
    app = pool_checkouts.wrap(response.wrap(_app(session_factory, mailer)))

    async with _client(app, leaving, "leaving-admin@example.invalid") as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "leaving-admin@example.invalid"}
        )

    assert deleted.status_code == 200, deleted.text
    assert sorted(mailer.seen) == [("staying-admin@example.invalid", True, 0)]
    async with session_factory() as session:
        assert await session.get(User, leaving) is None


async def test_another_operator_may_delete_their_own_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _people(session_factory)
    other_operator = await _make_member(
        session_factory,
        name="second-operator",
        tenant_id=TENANT_ZERO_ID,
        role="member",
        user_role="admin",
    )
    async with _client(
        _app(session_factory), other_operator, "second-operator@example.invalid"
    ) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    assert response.json()["refusal"] is None


async def test_the_only_operator_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    only_operator = await _make_member(
        session_factory,
        name="only-operator",
        tenant_id=TENANT_ZERO_ID,
        role="member",
        user_role="admin",
    )
    async with _client(
        _app(session_factory), only_operator, "only-operator@example.invalid"
    ) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    refusal = response.json()["refusal"]
    assert refusal is not None and "only platform operator" in refusal


# ── Deleting an account that signs in through WorkOS AuthKit ────────────────


async def _authkit_sign_in(
    session_factory: async_sessionmaker[AsyncSession], user_id: str, session_id: str
) -> str:
    async with session_factory() as session:
        row_id = await IdentitySessionStore().record(
            session,
            user_id=user_id,
            provider="workos",
            provider_user_id="user_LEAVING",
            session_id=session_id,
            encrypted_refresh_token="sealed-refresh-token",
            now=datetime.now(UTC),
        )
        await session.commit()
    return row_id


def _authkit_client(
    app: Any, user_id: str, email: str, identity_session: str
) -> httpx.AsyncClient:
    token = create_jwt(
        user_id,
        email,
        "user",
        TEST_KEYRING,
        TENANT_ZERO_ID,
        session_version=0,
        session_id=secrets.token_urlsafe(16),
        identity_session=identity_session,
        auth_time=datetime.now(UTC),
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={"switch_auth": token},
    )


async def _live(session_factory: async_sessionmaker[AsyncSession], row_id: str) -> bool:
    async with session_factory() as session:
        row = await IdentitySessionStore().get(session, row_id)
    return row is not None and row.ended_at is None


async def test_a_refused_deletion_ends_no_sign_in(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _make_member(
        session_factory, name="colleague", tenant_id=TENANT_ZERO_ID, role="member"
    )
    only_admin = await _make_member(
        session_factory, name="only-admin", tenant_id=TENANT_ZERO_ID, role="admin"
    )
    here = await _authkit_sign_in(session_factory, only_admin, "s-del-here")
    laptop = await _authkit_sign_in(session_factory, only_admin, "s-del-laptop")
    workos = _AuthKitSignOut({"s-del-here", "s-del-laptop"})
    app = _app(session_factory)
    app.state.identity_sessions = IdentitySessions(
        session_factory, workos, TEST_KEYRING
    )  # type: ignore[arg-type]
    async with _authkit_client(
        app, only_admin, "only-admin@example.invalid", here
    ) as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "only-admin@example.invalid"}
        )
    assert deleted.status_code == 409, deleted.text
    assert workos.asked == [] and workos.revoked == []
    assert await _live(session_factory, here)
    assert await _live(session_factory, laptop)


async def test_a_deletion_refused_late_keeps_this_browser_signed_in(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last-admin check the deletion repeats under its lock can refuse
    after the other devices were signed out; this browser's sign-in is only
    ended once the deletion has gone through."""
    _, member = await _people(session_factory)
    here = await _authkit_sign_in(session_factory, member, "s-late-here")
    laptop = await _authkit_sign_in(session_factory, member, "s-late-laptop")
    workos = _AuthKitSignOut({"s-late-here", "s-late-laptop"})
    app = _app(session_factory)
    app.state.identity_sessions = IdentitySessions(
        session_factory, workos, TEST_KEYRING
    )  # type: ignore[arg-type]

    async def refused_under_lock(*_args: Any, **_kwargs: Any) -> Any:
        raise AccountDeletionRefused("You're the only organization admin of Acme.")

    monkeypatch.setattr(AccountDeletion, "delete", refused_under_lock)
    async with _authkit_client(app, member, "leaving@example.invalid", here) as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "leaving@example.invalid"}
        )
        me = await client.get("/auth/me")
    assert deleted.status_code == 409, deleted.text
    assert workos.revoked == ["s-late-laptop"]
    assert await _live(session_factory, here)
    assert not await _live(session_factory, laptop)
    assert me.status_code == 200


async def test_a_deletion_whose_sign_ins_workos_cannot_list_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, member = await _people(session_factory)
    here = await _authkit_sign_in(session_factory, member, "s-list-here")
    laptop = await _authkit_sign_in(session_factory, member, "s-list-laptop")
    workos = _AuthKitSignOut({"s-list-here", "s-list-laptop"})
    workos.fail = AuthKitUnavailable("WorkOS answered 503.")
    app = _app(session_factory)
    app.state.identity_sessions = IdentitySessions(
        session_factory, workos, TEST_KEYRING
    )  # type: ignore[arg-type]
    async with _authkit_client(app, member, "leaving@example.invalid", here) as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "leaving@example.invalid"}
        )
    assert deleted.status_code == 502, deleted.text
    assert "1 of the account's sign-ins" in deleted.json()["detail"]
    assert await _live(session_factory, laptop)
    async with session_factory() as session:
        assert await session.get(User, member) is not None


async def test_a_deletion_ends_this_browsers_own_sign_in_at_workos_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Once the account is gone, so a browser that never follows a logout
    can't sign straight back in to a new account."""
    _, member = await _people(session_factory)
    here = await _authkit_sign_in(session_factory, member, "s-gone-here")
    await _authkit_sign_in(session_factory, member, "s-gone-laptop")
    await _authkit_sign_in(session_factory, member, "s-ran-out")
    workos = _AuthKitSignOut({"s-gone-here", "s-gone-laptop"})
    app = _app(session_factory)
    app.state.identity_sessions = IdentitySessions(
        session_factory, workos, TEST_KEYRING
    )  # type: ignore[arg-type]
    async with _authkit_client(app, member, "leaving@example.invalid", here) as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "leaving@example.invalid"}
        )
    assert deleted.status_code == 200, deleted.text
    # The others before the deletion, this browser's after it.
    assert workos.revoked == ["s-gone-laptop", "s-gone-here"]
    assert deleted.json()["end_session_url"] is None
    assert deleted.json()["identity_session_ended"] is True
    async with session_factory() as session:
        assert await session.get(User, member) is None


async def test_a_deletion_from_a_browser_on_no_workos_sign_in_does_not_say_one_ended(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The person may still hold a WorkOS session Switch knows nothing of,
    which would sign them straight back in."""
    _, member = await _people(session_factory)
    await _authkit_sign_in(session_factory, member, "s-other-laptop")
    workos = _AuthKitSignOut({"s-other-laptop"})
    app = _app(session_factory)
    app.state.identity_sessions = IdentitySessions(
        session_factory, workos, TEST_KEYRING
    )  # type: ignore[arg-type]
    async with _client(app, member, "leaving@example.invalid") as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "leaving@example.invalid"}
        )
    assert deleted.status_code == 200, deleted.text
    assert workos.revoked == ["s-other-laptop"]
    assert deleted.json()["end_session_url"] is None
    assert deleted.json()["identity_session_ended"] is False


async def test_a_sign_in_workos_wont_revoke_after_a_deletion_is_left_to_the_browser(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, member = await _people(session_factory)
    here = await _authkit_sign_in(session_factory, member, "s-stuck-here")
    workos = _AuthKitSignOut({"s-stuck-here"})
    workos.refuse = {"s-stuck-here"}
    app = _app(session_factory)
    app.state.identity_sessions = IdentitySessions(
        session_factory, workos, TEST_KEYRING
    )  # type: ignore[arg-type]
    async with _authkit_client(app, member, "leaving@example.invalid", here) as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "leaving@example.invalid"}
        )

    assert deleted.status_code == 200, deleted.text
    assert "session_id=s-stuck-here" in deleted.json()["end_session_url"]
    assert deleted.json()["identity_session_ended"] is False
    async with session_factory() as session:
        assert await session.get(User, member) is None


async def test_deleting_an_account_is_reported_as_the_person(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without it, people only ever arrive in the counts and never leave."""
    service, sink = recording_telemetry()
    monkeypatch.setattr(auth_routes, "current_telemetry", lambda: service)
    _, member = await _people(session_factory)
    async with _client(
        _app(session_factory), member, "leaving@example.invalid"
    ) as client:
        deleted = await client.request(
            "DELETE", "/auth/me", json={"email": "leaving@example.invalid"}
        )

    assert deleted.status_code == 200, deleted.text
    (event,) = sink.events("account_deleted")
    assert event["workspace_count"] == 1
    assert 0 <= event["age_days"] < 1
    (record,) = [r for r in sink.sent if r.name == "switch_core.account_deleted"]
    assert record.identity["user_id"] == service.person_ids(member).user_id  # type: ignore[union-attr]

"""Tenant resolution for the gateway (CHOO-2623, CHOO-2723): a request binds a
tenant of the *user*, from a membership row — never a guess, never a request
parameter.

`_resolve_tenant_id` (`gateway/auth.py`) implements the five cases from
`docs/old/multi-tenancy-phase2-tenants.md`, §4, in order: a tenant claim with a
matching membership binds it; a claim naming no membership is refused; no
claim with exactly one membership binds it; no claim with several is a 409
listing them when `GATEWAY_TENANT_CHOICE_ENABLED` is set, otherwise the same
403 every multi-membership account got before this phase; no memberships at
all is a 403. `TestAGatewayRequestBindsTheCallersTenant` and the classes below
drive real HTTP requests through `get_current_user` end to end — cookie in,
`app.tenant_id` on the database session out — the same way
`test_reference_types_routes.py` builds a route-scoped app rather than the
process-global `init_dependencies`, so nothing here leaks into another test.
`TestConcurrentRequests` runs two of those at once, in different tenants,
because the whole design rests on one request's tenant being invisible to
another.

`TestListTenantsEndpoint` and `TestSwitchTenantEndpoint` cover
`gateway/tenants.py`'s two routes (§5, §7): listing a caller's own tenants
without binding one, and re-minting the cookie once they pick one.
`TestTenantListingHoldsOneConnectionAtATime` is the one pinned in the design
by name — §7 rejects looping bound sessions from inside a request that
already holds a connection open, and this proves `list_tenant_memberships`
does not do that, on the same pool-of-one shape as
`TestARequestHoldsOneConnection` below.

Uses `httpx.AsyncClient` over `ASGITransport` rather than
`fastapi.testclient.TestClient`: the sync `TestClient` runs the app in a
separate thread with its own event loop, and the `session_factory` fixture's
connections belong to this test's loop — crossing that boundary is a real bug
class of its own (asyncpg futures tied to the wrong loop), not something to
paper over here.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from switch_core.db.engine import create_session_factory
from switch_core.db.models import (
    TENANT_ZERO_ID,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import auth as gw_auth
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import (
    TENANT_MEMBERSHIP_UNRESOLVED,
    TENANT_SELECTION_INVALID,
    TENANT_SELECTION_REQUIRED,
    create_jwt,
    decode_jwt,
    get_current_user,
    hash_password,
)
from switch_core.gateway.auth_routes import login
from switch_core.gateway.auth_routes import router as auth_router
from switch_core.gateway.schemas import LoginRequest
from switch_core.gateway.tenants import router as tenants_router
from switch_core.keys import Keyring
from switch_core.organization_directory import LocalDirectory
from switch_core.visibility.guards import get_operator_list
from switch_core.visibility.operators import OperatorList
from tests.conftest import empty_the_database
from tests.switch_core.gateway.login_limit_defaults import LOGIN_LIMIT_DEFAULTS

_SECRET = "unit-test-jwt-key-unit-test-jwt-key-unit-test"  # gitleaks:allow
_KEYRING = Keyring.parse("test:" + _SECRET, legacy_secret=None)
TENANT_B = "tenant-resolution-b"
NOT_A_MEMBER_TENANT = "tenant-resolution-not-a-member"


def _app(
    session_factory: async_sessionmaker[AsyncSession], *, choice_enabled: bool = False
) -> FastAPI:
    """A route-scoped app: real `get_current_user`, everything it depends on
    stubbed to the shared test database rather than through
    `init_dependencies` (see `test_reference_types_routes.py`'s `_app`)."""

    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.dependency_overrides[gw_deps.get_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: (
        LocalDirectory()
    )
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING, gateway_tenant_choice_enabled=choice_enabled
    )

    @app.get("/whoami")
    async def whoami(
        user: Annotated[User, Depends(get_current_user)],
        session: Annotated[AsyncSession, Depends(gw_deps.get_session)],
        hold: float = 0.0,
    ) -> dict:
        first = await _session_tenant(session)
        # `hold` lets a caller keep this request inside its transaction while
        # another one runs, so the second read below happens with both in
        # flight rather than one after the other.
        await asyncio.sleep(hold)
        return {
            "user_id": user.id,
            "db_tenant_id": first,
            "db_tenant_id_after": await _session_tenant(session),
        }

    return app


def _tenants_app(session_factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    """A route-scoped app for `gateway/tenants.py`'s routes, with the same
    stubbing approach as `_app` above."""

    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(tenants_router)
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: (
        LocalDirectory()
    )
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING,
        gateway_cookie_secure=False,
        gateway_tenant_choice_enabled=False,
    )
    return app


def _session_app(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    signup_mode: str,
    invite_email_enabled: bool = False,
    tenants_isolated: bool = True,
    operators: OperatorList | None = None,
    one_organization_one_workspace: bool = True,
    deployment_kind: str = "self_hosted",
) -> FastAPI:
    """A route-scoped app for `GET /auth/session`, stubbed as `_app` is."""

    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(auth_router)
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: (
        LocalDirectory()
    )
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING,
        gateway_signup_mode=signup_mode,
        gateway_max_workspaces_per_user=3,
        organizations_created_in_directory=False,
        trust_app_url="https://trust.example.test",
        one_organization_one_workspace=one_organization_one_workspace,
        invite_email_enabled=invite_email_enabled,
        deployment_kind=deployment_kind,
        gateway_support_email="support@example.test",
    )
    app.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: SimpleNamespace(
        tenants_isolated=tenants_isolated
    )
    if operators is not None:
        app.dependency_overrides[get_operator_list] = lambda: operators
    return app


async def _session_tenant(session: AsyncSession) -> str | None:
    row = await session.execute(text("SELECT current_setting('app.tenant_id', true)"))
    return row.scalar_one() or None


def _client(app: FastAPI, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={"switch_auth": token},
    )


def _login_config() -> SimpleNamespace:
    # The attributes `login` reads.
    return SimpleNamespace(
        gateway_password_login_enabled=True,
        keyring=_KEYRING,
        gateway_cookie_secure=False,
        **LOGIN_LIMIT_DEFAULTS,
    )


def _login_request() -> Request:
    """The request `login` counts its attempt against, from this computer."""
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [],
            "client": ("127.0.0.1", 50000),
        }
    )


def _tenant_claim(response: Response | httpx.Response) -> str | None:
    raw = response.headers.get("set-cookie")
    assert raw is not None, "no session cookie was minted"
    token = raw.split("switch_auth=", 1)[1].split(";", 1)[0]
    claim: str | None = decode_jwt(token, _KEYRING).get("tenant_id")
    return claim


async def _make_user(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    name: str,
    tenant_id: str,
) -> str:
    """A user with exactly one membership, in `tenant_id`."""
    async with session_factory() as session:
        if tenant_id != TENANT_ZERO_ID:
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
            await session.flush()
        user = User(name=name, email=f"{name}@example.invalid", role="user")
        session.add(user)
        await session.flush()
        session.add(TenantMember(tenant_id=tenant_id, user_id=user.id, role="member"))
        await session.commit()
        return user.id


async def _make_user_with_memberships(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    name: str,
    tenant_ids: list[str],
    role: str = "user",
) -> str:
    """A user with one membership in each of `tenant_ids`, creating whichever
    of them isn't tenant zero."""
    async with session_factory() as session:
        for tenant_id in tenant_ids:
            if tenant_id != TENANT_ZERO_ID:
                session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
                await session.flush()
        user = User(name=name, email=f"{name}@example.invalid", role=role)
        session.add(user)
        await session.flush()
        for tenant_id in tenant_ids:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=user.id, role="member")
            )
        await session.commit()
        return user.id


class TestSigningInSelectsFromCurrentMemberships:
    """Both interactive mint sites choose the claim from the user's memberships
    *as they are now*: the workspace they last used if they still belong to
    it, else their only one, else none.

    Checking against current memberships is load bearing. Signing in is the
    way out of a selection that has gone stale: a member removed from the
    workspace their cookie names is 403'd (`TENANT_SELECTION_INVALID`) on every
    request until something mints a cookie they can use. Carrying a previous
    tenant forward unchecked would strand them until their cookie expired
    (CHOO-2723).
    """

    async def _login(
        self, session_factory: async_sessionmaker[AsyncSession], email: str
    ) -> Response:
        response = Response()
        async with session_factory() as session:
            await login(
                LoginRequest(email=email, password="correct horse battery staple"),
                _login_request(),
                response,
                session,
                session_factory,
                UserStore(),
                _login_config(),
            )
        return response

    async def _password_user(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        name: str,
        tenant_ids: list[str],
        last_tenant_id: str | None,
    ) -> str:
        async with session_factory() as session:
            for tenant_id in tenant_ids:
                if tenant_id != TENANT_ZERO_ID:
                    session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
                    await session.flush()
            user = User(
                name=name,
                email=f"{name}@example.invalid",
                role="user",
                password_hash=hash_password("correct horse battery staple"),
                metadata_=(
                    {"last_tenant_id": last_tenant_id} if last_tenant_id else None
                ),
            )
            session.add(user)
            await session.flush()
            for tenant_id in tenant_ids:
                session.add(
                    TenantMember(tenant_id=tenant_id, user_id=user.id, role="member")
                )
            await session.commit()
            return user.id

    async def test_a_sole_membership_is_selected(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._password_user(
            session_factory,
            name="solo",
            tenant_ids=[TENANT_ZERO_ID],
            last_tenant_id=None,
        )
        response = await self._login(session_factory, "solo@example.invalid")
        assert _tenant_claim(response) == TENANT_ZERO_ID

    async def test_the_last_workspace_is_selected_among_several(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._password_user(
            session_factory,
            name="returning",
            tenant_ids=[TENANT_ZERO_ID, TENANT_B],
            last_tenant_id=TENANT_B,
        )
        response = await self._login(session_factory, "returning@example.invalid")
        assert _tenant_claim(response) == TENANT_B

    async def test_a_last_workspace_they_have_left_is_not_selected(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._password_user(
            session_factory,
            name="removed",
            tenant_ids=[TENANT_ZERO_ID, TENANT_B],
            last_tenant_id=NOT_A_MEMBER_TENANT,
        )
        response = await self._login(session_factory, "removed@example.invalid")
        assert _tenant_claim(response) is None

    async def test_a_stale_last_workspace_falls_back_to_the_sole_membership(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._password_user(
            session_factory,
            name="removed-solo",
            tenant_ids=[TENANT_ZERO_ID],
            last_tenant_id=NOT_A_MEMBER_TENANT,
        )
        response = await self._login(session_factory, "removed-solo@example.invalid")
        assert _tenant_claim(response) == TENANT_ZERO_ID

    async def test_several_with_no_history_select_none(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._password_user(
            session_factory,
            name="undecided-login",
            tenant_ids=[TENANT_ZERO_ID, TENANT_B],
            last_tenant_id=None,
        )
        response = await self._login(session_factory, "undecided-login@example.invalid")
        assert _tenant_claim(response) is None

    async def test_no_membership_selects_none(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._password_user(
            session_factory, name="homeless", tenant_ids=[], last_tenant_id=None
        )
        response = await self._login(session_factory, "homeless@example.invalid")
        assert _tenant_claim(response) is None


class TestSessionStateEndpoint:
    """`GET /auth/session` answers for every signed-in caller, including the
    ones `get_current_user` refuses, and its `state` agrees with what tenant
    resolution would do to the next request."""

    async def _get(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        token: str,
        *,
        signup_mode: str,
        invite_email_enabled: bool = False,
        tenants_isolated: bool = True,
        operators: OperatorList | None = None,
        one_organization_one_workspace: bool = True,
        deployment_kind: str = "self_hosted",
    ) -> httpx.Response:
        async with _client(
            _session_app(
                session_factory,
                signup_mode=signup_mode,
                invite_email_enabled=invite_email_enabled,
                tenants_isolated=tenants_isolated,
                operators=operators,
                one_organization_one_workspace=one_organization_one_workspace,
                deployment_kind=deployment_kind,
            ),
            token,
        ) as client:
            return await client.get("/auth/session")

    async def test_it_names_the_switch_trust_this_server_pairs_with(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="trust", tenant_ids=[TENANT_ZERO_ID]
        )
        token = create_jwt(
            user_id,
            "trust@example.invalid",
            "user",
            _KEYRING,
            TENANT_ZERO_ID,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        response = await self._get(session_factory, token, signup_mode="default_tenant")

        assert response.status_code == 200, response.text
        assert response.json()["trust_url"] == "https://trust.example.test"

    @pytest.mark.parametrize(
        ("deployment_kind", "support_email"),
        [("switch_cloud", "support@example.test"), ("self_hosted", None)],
    )
    async def test_it_names_where_support_messages_go_on_switch_cloud(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        deployment_kind: str,
        support_email: str | None,
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="support", tenant_ids=[TENANT_ZERO_ID]
        )
        token = create_jwt(
            user_id,
            "support@example.invalid",
            "user",
            _KEYRING,
            TENANT_ZERO_ID,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        response = await self._get(
            session_factory,
            token,
            signup_mode="default_tenant",
            deployment_kind=deployment_kind,
        )

        assert response.status_code == 200, response.text
        assert response.json()["support_email"] == support_email

    async def test_a_valid_claim_is_ready(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="ready", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "ready@example.invalid",
            "user",
            _KEYRING,
            TENANT_B,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        response = await self._get(session_factory, token, signup_mode="default_tenant")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["state"] == "ready"
        assert body["tenant"]["id"] == TENANT_B
        assert body["tenant"]["role"] == "member"
        assert {t["id"] for t in body["tenants"]} == {TENANT_ZERO_ID, TENANT_B}
        assert body["user"] == {
            "id": user_id,
            "name": "ready",
            "email": "ready@example.invalid",
            "is_operator": False,
            "hosted_operator": False,
        }

    @staticmethod
    def _operator_list(tmp_path: Path, ids: list[str]) -> OperatorList:
        path = tmp_path / "operators.json"
        path.write_text(json.dumps({"operators": ids}))
        os.chmod(path, 0o600)
        return OperatorList(path)

    async def test_hosted_operator_comes_from_the_operator_list(
        self, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
    ) -> None:
        """Someone on Core's operator list is a hosted operator, without being
        the server admin."""
        user_id = await _make_user_with_memberships(
            session_factory, name="listed", tenant_ids=[TENANT_ZERO_ID]
        )
        token = create_jwt(
            user_id,
            "listed@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        response = await self._get(
            session_factory,
            token,
            signup_mode="default_tenant",
            operators=self._operator_list(tmp_path, [user_id]),
        )

        assert response.status_code == 200, response.text
        user = response.json()["user"]
        assert (user["is_operator"], user["hosted_operator"]) == (False, True)

    async def test_the_server_admin_flag_never_makes_a_hosted_operator(
        self, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
    ) -> None:
        """`users.role == "admin"` is not the operator list: a server admin who
        isn't listed is not a hosted operator, and neither is anyone while the
        list is missing or not wired."""
        admin_id = await _make_user_with_memberships(
            session_factory, name="admin", tenant_ids=[TENANT_ZERO_ID], role="admin"
        )
        token = create_jwt(
            admin_id,
            "admin@example.invalid",
            "admin",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        listed_other = self._operator_list(tmp_path, ["someone-else"])
        missing = OperatorList(tmp_path / "missing.json")
        for operators in (listed_other, missing, None):
            response = await self._get(
                session_factory,
                token,
                signup_mode="default_tenant",
                operators=operators,
            )
            assert response.status_code == 200, response.text
            user = response.json()["user"]
            assert (user["is_operator"], user["hosted_operator"]) == (True, False)

    async def test_a_removal_from_the_list_shows_on_the_next_read(
        self, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="removed", tenant_ids=[TENANT_ZERO_ID]
        )
        token = create_jwt(
            user_id,
            "removed@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
        operators = self._operator_list(tmp_path, [user_id])

        first = await self._get(
            session_factory, token, signup_mode="default_tenant", operators=operators
        )
        path = tmp_path / "operators.json"
        path.write_text(json.dumps({"operators": []}))
        os.chmod(path, 0o600)
        second = await self._get(
            session_factory, token, signup_mode="default_tenant", operators=operators
        )

        assert first.json()["user"]["hosted_operator"] is True
        assert second.json()["user"]["hosted_operator"] is False

    async def test_no_claim_and_one_membership_is_ready(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user(session_factory, name="single", tenant_id=TENANT_B)
        token = create_jwt(
            user_id,
            "single@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (
            await self._get(session_factory, token, signup_mode="default_tenant")
        ).json()

        assert body["state"] == "ready"
        assert body["tenant"]["id"] == TENANT_B

    async def test_no_claim_and_several_memberships_needs_selection(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="chooser", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "chooser@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (
            await self._get(session_factory, token, signup_mode="default_tenant")
        ).json()

        assert body["state"] == "needs_selection"
        assert body["tenant"] is None
        assert len(body["tenants"]) == 2

    async def test_a_stale_claim_needs_selection_even_with_one_membership(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Tenant resolution refuses a claim naming no membership rather than
        falling back to the sole one, so reporting "ready" here would be
        contradicted by the very next request."""
        user_id = await _make_user(session_factory, name="stale", tenant_id=TENANT_B)
        token = create_jwt(
            user_id,
            "stale@example.invalid",
            "user",
            _KEYRING,
            NOT_A_MEMBER_TENANT,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (
            await self._get(session_factory, token, signup_mode="default_tenant")
        ).json()

        assert body["state"] == "needs_selection"
        assert body["tenant"] is None

    async def test_the_workspace_the_operator_entered_is_ready(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Tenant resolution lets the platform operator into any workspace that
        exists, so the one they entered is where the session is, not a reason
        to pick again."""
        operator_id = await _make_user(
            session_factory, name="operator", tenant_id=TENANT_ZERO_ID
        )
        entered = f"tenant-{uuid.uuid4().hex[:8]}"
        async with session_factory() as session:
            operator = await session.get(User, operator_id)
            assert operator is not None
            operator.role = "admin"
            session.add(Tenant(id=entered, slug=entered, name="Elsewhere"))
            await session.commit()
        token = create_jwt(
            operator_id,
            "operator@example.invalid",
            "admin",
            _KEYRING,
            entered,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (
            await self._get(session_factory, token, signup_mode="default_tenant")
        ).json()

        assert body["state"] == "ready"
        assert body["tenant"]["id"] == entered
        assert body["tenant"]["name"] == "Elsewhere"
        assert {t["id"] for t in body["tenants"]} == {TENANT_ZERO_ID}

    async def test_a_claim_naming_no_workspace_is_not_rescued_for_the_operator(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        operator_id = await _make_user(
            session_factory, name="operator-stale", tenant_id=TENANT_ZERO_ID
        )
        async with session_factory() as session:
            operator = await session.get(User, operator_id)
            assert operator is not None
            operator.role = "admin"
            await session.commit()
        token = create_jwt(
            operator_id,
            "operator-stale@example.invalid",
            "admin",
            _KEYRING,
            "gone",
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (
            await self._get(session_factory, token, signup_mode="default_tenant")
        ).json()

        assert body["state"] == "needs_selection"

    async def test_no_membership_needs_a_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="nowhere", tenant_ids=[]
        )
        token = create_jwt(
            user_id,
            "nowhere@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (await self._get(session_factory, token, signup_mode="open")).json()

        assert body["state"] == "needs_workspace"
        assert body["tenants"] == []
        assert body["can_create_workspace"] is True

    async def test_invite_only_still_lets_an_org_admin_add_a_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """`invite_only` refuses new organizations, not a workspace an
        `org_admin` adds to theirs, and the session state says both, where
        organizations may have more than one workspace."""
        admin_id = await _make_user(
            session_factory, name="org-admin", tenant_id=TENANT_ZERO_ID
        )
        member_id = await _make_user(
            session_factory, name="plain-member", tenant_id=TENANT_ZERO_ID
        )
        async with session_factory() as session:
            for user_id, role in ((admin_id, "org_admin"), (member_id, "member")):
                member = await session.get(
                    OrganizationMember, (TENANT_ZERO_ID, user_id)
                )
                if member is None:
                    session.add(
                        OrganizationMember(
                            organization_id=TENANT_ZERO_ID, user_id=user_id, role=role
                        )
                    )
                else:
                    member.role = role
            await session.commit()

        as_admin = (
            await self._get(
                session_factory,
                create_jwt(
                    admin_id,
                    "a@example.invalid",
                    "user",
                    _KEYRING,
                    TENANT_ZERO_ID,
                    session_version=0,
                    auth_time=datetime.now(UTC),
                    session_id=secrets.token_urlsafe(16),
                    identity_session=None,
                ),
                signup_mode="invite_only",
                one_organization_one_workspace=False,
            )
        ).json()
        as_member = (
            await self._get(
                session_factory,
                create_jwt(
                    member_id,
                    "m@example.invalid",
                    "user",
                    _KEYRING,
                    TENANT_ZERO_ID,
                    session_version=0,
                    auth_time=datetime.now(UTC),
                    session_id=secrets.token_urlsafe(16),
                    identity_session=None,
                ),
                signup_mode="invite_only",
                one_organization_one_workspace=False,
            )
        ).json()

        assert (as_admin["can_create_workspace"], as_admin["can_add_workspace"]) == (
            False,
            True,
        )
        assert (
            as_member["can_create_workspace"],
            as_member["can_add_workspace"],
        ) == (False, False)

    async def test_an_org_admin_is_offered_every_workspace_of_the_organization(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The session's `tenants` are the workspaces the caller may switch to,
        so an `org_admin` sees the organization's workspaces they hold no
        membership in, and a member of the same workspace does not. The
        dashboard relies on it to follow a link naming one of them."""
        admin_id = await _make_user(
            session_factory, name="covering-admin", tenant_id=TENANT_ZERO_ID
        )
        member_id = await _make_user(
            session_factory, name="plain-colleague", tenant_id=TENANT_ZERO_ID
        )
        async with session_factory() as session:
            session.add(
                Tenant(
                    id=TENANT_B,
                    slug=TENANT_B,
                    name=TENANT_B,
                    organization_id=TENANT_ZERO_ID,
                )
            )
            for user_id, role in ((admin_id, "org_admin"), (member_id, "member")):
                member = await session.get(
                    OrganizationMember, (TENANT_ZERO_ID, user_id)
                )
                if member is None:
                    session.add(
                        OrganizationMember(
                            organization_id=TENANT_ZERO_ID, user_id=user_id, role=role
                        )
                    )
                else:
                    member.role = role
            await session.commit()

        def token(user_id: str) -> str:
            return create_jwt(
                user_id,
                "x@example.invalid",
                "user",
                _KEYRING,
                TENANT_ZERO_ID,
                session_version=0,
                auth_time=datetime.now(UTC),
                session_id=secrets.token_urlsafe(16),
                identity_session=None,
            )

        as_admin = (
            await self._get(
                session_factory, token(admin_id), signup_mode="default_tenant"
            )
        ).json()
        as_member = (
            await self._get(
                session_factory, token(member_id), signup_mode="default_tenant"
            )
        ).json()

        covered = next(t for t in as_admin["tenants"] if t["id"] == TENANT_B)
        assert covered["role"] == "admin"
        assert covered["organization_role"] == "org_admin"
        assert {t["id"] for t in as_member["tenants"]} == {TENANT_ZERO_ID}

    async def test_someone_who_created_an_organization_is_offered_no_other(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="founded", tenant_ids=[]
        )
        async with session_factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            user.organizations_created = 1
            await session.commit()
        token = create_jwt(
            user_id,
            "founded@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        ruled = (await self._get(session_factory, token, signup_mode="open")).json()
        unruled = (
            await self._get(
                session_factory,
                token,
                signup_mode="open",
                one_organization_one_workspace=False,
            )
        ).json()

        assert ruled["can_create_workspace"] is False
        assert unruled["can_create_workspace"] is True

    async def test_an_org_admin_is_offered_no_second_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        admin_id = await _make_user(
            session_factory, name="sole-org-admin", tenant_id=TENANT_ZERO_ID
        )
        async with session_factory() as session:
            member = await session.get(OrganizationMember, (TENANT_ZERO_ID, admin_id))
            if member is None:
                session.add(
                    OrganizationMember(
                        organization_id=TENANT_ZERO_ID,
                        user_id=admin_id,
                        role="org_admin",
                    )
                )
            else:
                member.role = "org_admin"
            await session.commit()
        token = create_jwt(
            admin_id,
            "a@example.invalid",
            "user",
            _KEYRING,
            TENANT_ZERO_ID,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (await self._get(session_factory, token, signup_mode="open")).json()
        unruled = (
            await self._get(
                session_factory,
                token,
                signup_mode="open",
                one_organization_one_workspace=False,
            )
        ).json()

        assert body["state"] == "ready"
        assert body["can_add_workspace"] is False
        assert body["one_workspace_per_organization"] is True
        assert unruled["can_add_workspace"] is True
        assert unruled["one_workspace_per_organization"] is False

    async def test_invite_only_offers_no_workspace_creation(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="waiting", tenant_ids=[]
        )
        token = create_jwt(
            user_id,
            "waiting@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (
            await self._get(session_factory, token, signup_mode="invite_only")
        ).json()

        assert body["state"] == "needs_workspace"
        assert body["can_create_workspace"] is False

    async def test_a_server_not_isolating_tenants_offers_no_workspace_creation(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="single", tenant_ids=[TENANT_ZERO_ID]
        )
        token = create_jwt(
            user_id,
            "single@example.invalid",
            "admin",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        body = (
            await self._get(
                session_factory, token, signup_mode="open", tenants_isolated=False
            )
        ).json()

        assert body["can_create_workspace"] is False

    async def test_it_says_whether_invitations_are_e_mailed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="mailer", tenant_ids=[TENANT_B]
        )
        token = create_jwt(
            user_id,
            "mailer@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        off = await self._get(session_factory, token, signup_mode="open")
        on = await self._get(
            session_factory, token, signup_mode="open", invite_email_enabled=True
        )

        assert off.json()["invite_email_enabled"] is False
        assert on.json()["invite_email_enabled"] is True

    async def test_an_unauthenticated_caller_is_401(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=_session_app(session_factory, signup_mode="open")
            ),
            base_url="http://test",
        ) as client:
            response = await client.get("/auth/session")

        assert response.status_code == 401


class TestAGatewayRequestBindsTheCallersTenant:
    async def test_the_sessions_tenant_matches_the_users_membership(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_store = UserStore()
        async with session_factory() as session:
            user = User(name="Ada", email="ada@example.invalid", role="user")
            # UserStore.create also inserts the tenant_members row — see its
            # docstring — landing this user in tenant zero, since no request
            # context is bound while seeding it here.
            await user_store.create(session, user)
            await session.commit()
            user_id = user.id

        token = create_jwt(
            user_id,
            "ada@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
        async with _client(_app(session_factory), token) as client:
            response = await client.get("/whoami")

        assert response.status_code == 200
        body = response.json()
        assert body["user_id"] == user_id
        assert body["db_tenant_id"] == TENANT_ZERO_ID

    async def test_a_request_with_no_cookie_is_rejected(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        transport = httpx.ASGITransport(app=_app(session_factory))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.get("/whoami")

        assert response.status_code == 401


class TestAClaimSelectsAMembership:
    """Case 1 and case 2 of `_resolve_tenant_id`: a tenant claim binds if it
    names a membership, and is refused otherwise — the claim never widens
    what the caller may see beyond what a live membership row already grants
    (CHOO-2723)."""

    async def test_a_claim_binds_even_with_several_memberships(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The exact case blanket 403 used to refuse outright: two
        memberships, resolved by the claim rather than guessed at."""
        user_id = await _make_user_with_memberships(
            session_factory, name="claimant", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "claimant@example.invalid",
            "user",
            _KEYRING,
            TENANT_B,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_app(session_factory), token) as client:
            response = await client.get("/whoami")

        assert response.status_code == 200, response.text
        assert response.json()["db_tenant_id"] == TENANT_B

    async def test_a_claim_naming_no_membership_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user(
            session_factory, name="mismatched", tenant_id=TENANT_ZERO_ID
        )
        token = create_jwt(
            user_id,
            "mismatched@example.invalid",
            "user",
            _KEYRING,
            NOT_A_MEMBER_TENANT,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_app(session_factory), token) as client:
            response = await client.get("/whoami")

        assert response.status_code == 403
        detail = response.json()["detail"]
        assert detail["error"] == TENANT_SELECTION_INVALID
        # A caller in this state fixes it themselves — `GET /tenants` and the
        # switch route both still work — so the message must not send them to
        # an administrator. Member removal makes this the common 403.
        assert "administrator" not in detail["message"]
        # The cookie is `lax`, so a cross-site navigation can reach this path;
        # clearing someone's selection off the back of a stale or forged
        # claim would be worse than just refusing (§4 of the design doc).
        assert "set-cookie" not in response.headers


class TestNoClaimWithSeveralMemberships:
    """Case 4: behind `GATEWAY_TENANT_CHOICE_ENABLED`. Off, a multi-membership
    account with no selection gets exactly the 403 every account got before
    this phase — nobody who could sign in before is broken by it shipping. On,
    it gets the list to choose from instead of a guess."""

    async def test_flag_off_is_the_same_403_as_before(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="undecided", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "undecided@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(
            _app(session_factory, choice_enabled=False), token
        ) as client:
            response = await client.get("/whoami")

        assert response.status_code == 403
        assert response.json()["detail"]["error"] == TENANT_MEMBERSHIP_UNRESOLVED

    async def test_flag_off_is_a_warning_not_an_error(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="unpicked", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "unpicked@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        with caplog.at_level("INFO", logger=gw_auth.logger.name):
            async with _client(
                _app(session_factory, choice_enabled=False), token
            ) as client:
                await client.get("/whoami")

        [record] = [r for r in caplog.records if user_id in r.getMessage()]
        assert record.levelname == "WARNING"

    async def test_flag_on_is_409_with_the_choices(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="chooser", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "chooser@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_app(session_factory, choice_enabled=True), token) as client:
            response = await client.get("/whoami")

        assert response.status_code == 409
        detail = response.json()["detail"]
        # Discriminated, because FastAPI's own validation failures are also
        # `{"detail": [...]}` and 409 is a plausible status for some future
        # conflict elsewhere in the API. A client branches on `error`, not on
        # the shape of what it got.
        assert detail["error"] == TENANT_SELECTION_REQUIRED
        assert {choice["id"] for choice in detail["tenants"]} == {
            TENANT_ZERO_ID,
            TENANT_B,
        }

    async def test_the_choose_one_body_costs_no_second_lookup(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`_resolve_tenant_id` reads the exemption once and reuses the answer
        for the 409's body. It is the function every authenticated request
        goes through, and the case that builds a body is the one where a
        second `SECURITY DEFINER` round trip would be easiest not to notice."""
        calls = 0
        real = gw_auth.tenants_bindable_by_user

        async def counting(*args: object, **kwargs: object) -> list[str]:
            nonlocal calls
            calls += 1
            return await real(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(gw_auth, "tenants_bindable_by_user", counting)
        monkeypatch.setattr(gw_auth, "tenants_of_user", _never)

        user_id = await _make_user_with_memberships(
            session_factory, name="counted", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "counted@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_app(session_factory, choice_enabled=True), token) as client:
            response = await client.get("/whoami")

        assert response.status_code == 409
        assert calls == 1


async def _never(*args: object, **kwargs: object) -> list[str]:
    raise AssertionError("tenant resolution asked a second lookup")


class TestAUserWithNoMembership:
    """The failure has no current cause — every creation path leaves a
    membership — but it must be legible if one ever appears, rather than the
    opaque 500 an uncaught error would produce."""

    async def test_the_response_is_403_and_names_no_user_id(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Inserted directly, not through UserStore.create, precisely because
        # that would give them the membership this test needs them to lack.
        async with session_factory() as session:
            user = User(name="orphan", email="orphan@example.invalid", role="user")
            session.add(user)
            await session.commit()
            user_id = user.id

        token = create_jwt(
            user_id,
            "orphan@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
        async with _client(_app(session_factory), token) as client:
            response = await client.get("/whoami")

        assert response.status_code == 403
        detail = response.json()["detail"]
        assert detail["error"] == TENANT_MEMBERSHIP_UNRESOLVED
        assert user_id not in detail["message"]

    async def test_it_is_logged_at_info_once_an_hour(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            user = User(name="newcomer", email="newcomer@example.invalid", role="user")
            session.add(user)
            await session.commit()
            user_id = user.id
        token = create_jwt(
            user_id,
            "newcomer@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
        clock = [1000.0]
        monkeypatch.setattr(
            gw_auth, "time", SimpleNamespace(monotonic=lambda: clock[0])
        )

        with caplog.at_level("INFO", logger=gw_auth.logger.name):
            async with _client(_app(session_factory), token) as client:
                statuses = [(await client.get("/whoami")).status_code]
                clock[0] += 3599
                statuses.append((await client.get("/whoami")).status_code)
                clock[0] += 2
                statuses.append((await client.get("/whoami")).status_code)

        assert statuses == [403, 403, 403]
        lines = [r for r in caplog.records if user_id in r.getMessage()]
        assert [r.levelname for r in lines] == ["INFO", "INFO"]


class TestConcurrentRequests:
    async def test_two_requests_in_different_tenants_do_not_see_each_other(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        zero_user = await _make_user(
            session_factory, name="inzero", tenant_id=TENANT_ZERO_ID
        )
        b_user = await _make_user(session_factory, name="inb", tenant_id=TENANT_B)
        app = _app(session_factory)

        async def _call(user_id: str, name: str) -> dict:
            token = create_jwt(
                user_id,
                f"{name}@example.invalid",
                "user",
                _KEYRING,
                None,
                session_version=0,
                auth_time=datetime.now(UTC),
                session_id=secrets.token_urlsafe(16),
                identity_session=None,
            )
            async with _client(app, token) as client:
                response = await client.get("/whoami", params={"hold": 0.2})
            assert response.status_code == 200, response.text
            return response.json()

        # Both are inside their own transaction for the whole `hold`, so the
        # second read in each happens while the other request is live. A
        # tenant that leaked — through the contextvar or through a shared
        # connection — would show up there.
        in_zero, in_b = await asyncio.gather(
            _call(zero_user, "inzero"), _call(b_user, "inb")
        )

        assert in_zero["db_tenant_id"] == TENANT_ZERO_ID
        assert in_zero["db_tenant_id_after"] == TENANT_ZERO_ID
        assert in_b["db_tenant_id"] == TENANT_B
        assert in_b["db_tenant_id_after"] == TENANT_B


class TestListTenantsEndpoint:
    async def test_lists_every_tenant_the_caller_belongs_to(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="lister", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "lister@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_tenants_app(session_factory), token) as client:
            response = await client.get("/tenants")

        assert response.status_code == 200, response.text
        by_id = {row["id"]: row for row in response.json()}
        assert set(by_id) == {TENANT_ZERO_ID, TENANT_B}
        assert by_id[TENANT_ZERO_ID]["role"] == "member"
        assert by_id[TENANT_B]["slug"] == TENANT_B

    async def test_a_caller_with_no_selection_can_still_list(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The whole point of authenticating this route independently of
        `get_current_user`: a multi-membership caller with no claim cannot
        pass `get_current_user` at all, but must still be able to reach this
        list in order to pick one."""
        user_id = await _make_user_with_memberships(
            session_factory, name="undecided2", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "undecided2@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_tenants_app(session_factory), token) as client:
            response = await client.get("/tenants")

        assert response.status_code == 200
        assert {row["id"] for row in response.json()} == {TENANT_ZERO_ID, TENANT_B}


class TestSwitchTenantEndpoint:
    async def test_switching_reminds_the_cookie_with_the_new_claim(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            session_factory, name="switcher", tenant_ids=[TENANT_ZERO_ID, TENANT_B]
        )
        token = create_jwt(
            user_id,
            "switcher@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_tenants_app(session_factory), token) as client:
            response = await client.post(f"/tenants/{TENANT_B}/switch")

        assert response.status_code == 200, response.text
        assert response.json()["id"] == user_id
        assert _tenant_claim(response) == TENANT_B
        async with session_factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            assert UserStore().last_tenant_id(user) == TENANT_B

    async def test_switching_to_a_tenant_you_do_not_belong_to_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user(
            session_factory, name="notmember", tenant_id=TENANT_ZERO_ID
        )
        token = create_jwt(
            user_id,
            "notmember@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_tenants_app(session_factory), token) as client:
            response = await client.post(f"/tenants/{TENANT_B}/switch")

        assert response.status_code == 403


@pytest_asyncio.fixture
async def one_connection_session_factory(
    postgres_schema: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A pool of exactly one connection, and a short timeout for waiting on it.

    Makes "how many connections does a request hold at once?" an assertion
    rather than an inspection: a request needing two deadlocks against itself
    and fails on the timeout instead of quietly halving pool capacity in
    production.
    """
    engine = create_async_engine(
        postgres_schema, pool_size=1, max_overflow=0, pool_timeout=5
    )
    await empty_the_database(engine)
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


class TestARequestHoldsOneConnection:
    """Tenant resolution's session is opened and closed inside
    `get_current_user`, before the request's own session is touched, so an
    authenticated request never holds two pooled connections at once.

    Held as a yield dependency instead — the shape this replaced — the
    resolution session would keep its connection, idle in a transaction
    nothing ever ends, for the whole request. On a pool of one that is a
    deadlock; on a real pool it is half the capacity and every request one
    `idle_in_transaction_session_timeout` away from failing.
    """

    async def test_an_authenticated_request_completes_on_a_pool_of_one(
        self, one_connection_session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user(
            one_connection_session_factory, name="solo", tenant_id=TENANT_ZERO_ID
        )
        token = create_jwt(
            user_id,
            "solo@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(_app(one_connection_session_factory), token) as client:
            response = await client.get("/whoami")

        assert response.status_code == 200, response.text
        assert response.json()["db_tenant_id"] == TENANT_ZERO_ID

    async def test_authenticated_user_stays_attached_for_endpoint_writes(
        self, one_connection_session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user(
            one_connection_session_factory, name="editable", tenant_id=TENANT_ZERO_ID
        )
        token = create_jwt(
            user_id,
            "editable@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
        app = _app(one_connection_session_factory)

        @app.post("/rename")
        async def rename(
            user: Annotated[User, Depends(get_current_user)],
            session: Annotated[AsyncSession, Depends(gw_deps.get_session)],
        ) -> dict:
            assert not session.in_transaction()
            user.name = "Updated"
            await session.commit()
            return {"id": user.id}

        async with _client(app, token) as client:
            response = await client.post("/rename")
        assert response.status_code == 200, response.text
        async with one_connection_session_factory() as db:
            user = await db.get(User, user_id)
            assert user.name == "Updated"


class TestTenantListingHoldsOneConnectionAtATime:
    """§7, pinned the same way as `TestARequestHoldsOneConnection` above: a
    caller with several tenants to list must never need two pooled
    connections open at once to see them.

    This is the test the design calls out as most likely to be written so it
    cannot fail: a fixture that merely *builds* a pool of one proves nothing
    by itself unless the work under test would actually need two connections
    at the same moment to satisfy it. Two memberships are the minimum that
    makes that possible — `list_tenant_memberships` reading them one tenant
    at a time, sequentially, is exactly what keeps this passing on a pool of
    one rather than timing out.
    """

    async def test_listing_two_tenants_completes_on_a_pool_of_one(
        self, one_connection_session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            one_connection_session_factory,
            name="poolsolo",
            tenant_ids=[TENANT_ZERO_ID, TENANT_B],
        )
        token = create_jwt(
            user_id,
            "poolsolo@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(
            _tenants_app(one_connection_session_factory), token
        ) as client:
            response = await client.get("/tenants")

        assert response.status_code == 200, response.text
        assert {row["id"] for row in response.json()} == {TENANT_ZERO_ID, TENANT_B}


class TestSigningInHoldsOneConnectionAtATime:
    """The sign-in surface reads the user on the system session and then
    looks up memberships on sessions of its own. Doing both at once would
    need two pooled connections per request — deadlocking on a pool of one,
    and quietly halving capacity on a real one. Each route below has to end
    its read before the lookup starts."""

    async def test_password_login_completes_on_a_pool_of_one(
        self, one_connection_session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        factory = one_connection_session_factory
        async with factory() as session:
            user = User(
                name="poollogin",
                email="poollogin@example.invalid",
                role="user",
                password_hash=hash_password("correct horse battery staple"),
            )
            session.add(user)
            await session.flush()
            session.add(
                TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role="member")
            )
            await session.commit()

        response = Response()
        async with factory() as session:
            await login(
                LoginRequest(
                    email="poollogin@example.invalid",
                    password="correct horse battery staple",
                ),
                _login_request(),
                response,
                session,
                factory,
                UserStore(),
                _login_config(),
            )

        assert _tenant_claim(response) == TENANT_ZERO_ID

    async def test_session_state_completes_on_a_pool_of_one(
        self, one_connection_session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _make_user_with_memberships(
            one_connection_session_factory,
            name="poolstate",
            tenant_ids=[TENANT_ZERO_ID, TENANT_B],
        )
        token = create_jwt(
            user_id,
            "poolstate@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )

        async with _client(
            _session_app(one_connection_session_factory, signup_mode="open"), token
        ) as client:
            response = await client.get("/auth/session")

        assert response.status_code == 200, response.text
        assert response.json()["state"] == "needs_selection"

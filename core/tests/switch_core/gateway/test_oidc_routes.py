from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from authlib.integrations.starlette_client import OAuthError
from fastapi import BackgroundTasks, FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import RedirectResponse
from starlette.testclient import TestClient

import switch_core.gateway.oidc_routes as oidc_routes
from switch_core.apps.urls import InstalledAppUrls
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.config import SwitchConfig
from switch_core.db.models import (
    TENANT_ZERO_ID,
    OidcIdentity,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.user_store import OidcIdentityRaceError, UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import decode_jwt, hash_password
from switch_core.gateway.auth_routes import auth_config
from switch_core.gateway.dependencies import get_config
from switch_core.gateway.sign_in_flow import challenge_of
from switch_core.organization_directory import (
    LocalDirectory,
)
from switch_core.telemetry.attribution import attributed
from tests.telemetry_records import recording_telemetry


def _tenant_claim(set_cookie: str) -> str | None:
    token = set_cookie.split("switch_auth=", 1)[1].split(";", 1)[0]
    claim: str | None = decode_jwt(token, _config().keyring).get("tenant_id")
    return claim


def _sign_in_error(response: RedirectResponse) -> str | None:
    """The reason a sign-in that did not finish names on the sign-in page it
    lands on, or None when it signed in."""
    location = urlsplit(response.headers["location"])
    if location.path != "/login":
        return None
    return parse_qs(location.query).get("sign_in_error", [None])[0]


class _Unused:
    """A dependency the sign-in under test never reaches."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"{name} was not expected to be used")


def _as_lifecycle(fake: object) -> ClientLifecycleService:
    """Type a test double as the dependency it stands in for."""
    return cast(ClientLifecycleService, fake)


_NO_LIFECYCLE = _as_lifecycle(_Unused())


class _AppUrls(InstalledAppUrls):
    """The URLs installed apps are served at, as `apps/urls.py` answers them."""

    def __init__(self, *urls: str) -> None:
        self._listed = urls

    def trusted_urls(self) -> tuple[str, ...]:
        return self._listed

    async def urls(self) -> tuple[str, ...]:
        return self._listed


_NO_APPS = _AppUrls()


def _installed(monkeypatch: pytest.MonkeyPatch, *urls: str) -> None:
    """Apps served at `urls` are installed, as sign-in reads them."""
    monkeypatch.setitem(gw_deps._state, "app_urls", _AppUrls(*urls))


@pytest.fixture(autouse=True)
def _no_apps_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch)


def _config(**overrides: object) -> SwitchConfig:
    base: dict[str, object] = dict(
        db_host="h",
        db_port="5432",
        db_user="u",
        db_password="p",
        db_name="d",
        id_server_name="m",
        agent_registration_token="t",
        secret_keys="test:" + "x" * 40,
        gateway_admin_email="a@b.c",
        gateway_admin_password="pw",
        gateway_oidc_issuer_url="https://idp.example",
        gateway_oidc_client_id="cid",
        gateway_oidc_client_secret="sec",
        gateway_oidc_scopes="openid email profile",
    )
    base.update(overrides)
    return SwitchConfig(**base)  # type: ignore[arg-type]


class _FakeClient:
    """Stands in for the authlib OIDC client at the callback."""

    def __init__(self, token: dict) -> None:
        self._token = token

    async def authorize_access_token(self, _request: object) -> dict:
        return self._token


class _FakeClientNoUserinfoInToken:
    """A token with no embedded userinfo, forcing the userinfo HTTP call."""

    def __init__(self, userinfo_error: Exception) -> None:
        self._userinfo_error = userinfo_error

    async def authorize_access_token(self, _request: object) -> dict:
        return {"access_token": "at"}

    async def userinfo(self, **_kwargs: object) -> dict:
        raise self._userinfo_error


class TestOidcCallback:
    async def test_provisions_user_and_sets_session_cookie(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        token = {
            "userinfo": {
                "email": "alice@example.com",
                "email_verified": True,
                "sub": "okta|123",
                "name": "Alice",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )

            assert response.status_code == 303
            set_cookie = response.headers.get("set-cookie")
            assert set_cookie is not None and "switch_auth=" in set_cookie
            # Signing in selects a workspace only from the user's *current*
            # memberships — here, the one just created. Signing in is the
            # recovery path out of a selection that has gone stale (a removed
            # member is 403'd on every request until something mints a claim
            # they can use), so it must never carry a previous claim forward
            # unchecked (CHOO-2723).
            assert _tenant_claim(set_cookie) == TENANT_ZERO_ID

            user = await UserStore().get_by_email(session, "alice@example.com")
            assert user is not None
            assert user.role == "user"
            assert user.password_hash is None
            assert user.metadata_ is None
            # The identity provider asserted the address verified.
            assert user.email_verified_at is not None
            linked = await UserStore().get_by_oidc_identity(
                session, iss="https://idp.example", sub="okta|123", match_legacy=True
            )
            assert linked is not None and linked.id == user.id

    @pytest.mark.parametrize("email_verified", [False, None, "false"])
    async def test_unverified_email_is_rejected(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        email_verified: object,
    ) -> None:
        # An absent claim is as untrusted as an explicit false.
        claims: dict[str, object] = {
            "email": "mallory@example.com",
            "sub": "okta|9",
            "name": "Mallory",
        }
        if email_verified is not None:
            claims["email_verified"] = email_verified
        token = {"userinfo": claims}
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "email_unverified"

    @pytest.mark.parametrize("email_verified", [False, None, "false"])
    async def test_unverified_email_provisions_when_check_disabled(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        email_verified: object,
    ) -> None:
        # Okta's org authorization server reports false (or omits the claim)
        # for directory-provisioned users, so a deployment that vouches for its
        # IdP's addresses must be able to opt out.
        claims: dict[str, object] = {
            "email": "bob@example.com",
            "sub": "okta|55",
            "name": "Bob",
        }
        if email_verified is not None:
            claims["email_verified"] = email_verified
        monkeypatch.setattr(
            oidc_routes, "_client", lambda: _FakeClient({"userinfo": claims})
        )

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(gateway_oidc_require_email_verified=False),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )

            assert response.status_code == 303
            user = await UserStore().get_by_email(session, "bob@example.com")
            assert user is not None
            linked = await UserStore().get_by_oidc_identity(
                session, iss="https://idp.example", sub="okta|55", match_legacy=True
            )
            assert linked is not None and linked.id == user.id
            # Signing in is allowed; proving the address is not assumed, so
            # what needs a confirmed address stays refused.
            assert user.email_verified_at is None

    async def test_missing_email_claim_still_rejected_when_check_disabled(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Opting out of the verified-email check must not weaken anything else.
        token = {"userinfo": {"sub": "okta|56", "email_verified": False}}
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(gateway_oidc_require_email_verified=False),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "misconfigured"

    async def test_email_collision_still_rejected_when_check_disabled(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The takeover guard is independent of the verified-email check.
        async with session_factory() as session:
            await UserStore().create(
                session,
                User(
                    name="Admin",
                    email="admin2@example.com",
                    role="admin",
                    password_hash=hash_password("pw"),
                ),
            )
            await session.commit()

        token = {
            "userinfo": {
                "email": "admin2@example.com",
                "email_verified": False,
                "sub": "okta|attacker2",
                "name": "Not Admin",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(gateway_oidc_require_email_verified=False),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "account_conflict"

    async def test_verified_email_links_to_existing_account(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A verified token whose email matches an existing (password) account
        # but whose subject does not must land the login in that account,
        # rather than being refused: accounts are keyed on verified email, not
        # on login method.
        async with session_factory() as session:
            admin = User(
                name="Admin",
                email="admin@example.com",
                role="admin",
                password_hash=hash_password("pw"),
                email_verified_at=datetime.now(UTC),
            )
            await UserStore().create(session, admin)
            await session.commit()
            admin_id = admin.id

        token = {
            "userinfo": {
                "email": "admin@example.com",
                "email_verified": True,
                "sub": "okta|second-device",
                "name": "Admin",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert response.status_code == 303

            user = await UserStore().get_by_email(session, "admin@example.com")
            assert user is not None
            assert user.id == admin_id
            # The link must not weaken password login on the account.
            assert user.password_hash is not None
            assert user.role == "admin"

            linked = await UserStore().get_by_oidc_identity(
                session,
                iss="https://idp.example",
                sub="okta|second-device",
                match_legacy=True,
            )
            assert linked is not None and linked.id == admin_id

    async def test_verified_email_is_not_linked_to_an_unconfirmed_password_account(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Whoever made the password may not own the address: linking would let
        # them into the account its owner then signs in to.
        async with session_factory() as session:
            squatter = User(
                name="Squatter",
                email="victim@example.com",
                role="user",
                password_hash=hash_password("pw"),
            )
            await UserStore().create(session, squatter)
            await session.commit()

        token = {
            "userinfo": {
                "email": "victim@example.com",
                "email_verified": True,
                "sub": "okta|victim",
                "name": "Victim",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "email_unconfirmed_link"
            assert (
                await UserStore().get_by_oidc_identity(
                    session,
                    iss="https://idp.example",
                    sub="okta|victim",
                    match_legacy=True,
                )
                is None
            )

    async def test_bound_identity_is_not_relinked_by_a_different_claimed_email(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Once (iss, sub) is linked, that binding decides the account on every
        # later login, regardless of what email the claim carries this time.
        token = {
            "userinfo": {
                "email": "carol@example.com",
                "email_verified": True,
                "sub": "okta|77",
                "name": "Carol",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            first = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert first.status_code == 303
            carol = await UserStore().get_by_email(session, "carol@example.com")
            assert carol is not None
            carol_id = carol.id

        other_email_token = {
            "userinfo": {
                "email": "carol-renamed@example.com",
                "email_verified": True,
                "sub": "okta|77",
                "name": "Carol",
            }
        }
        monkeypatch.setattr(
            oidc_routes, "_client", lambda: _FakeClient(other_email_token)
        )

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert response.status_code == 303
            linked = await UserStore().get_by_oidc_identity(
                session, iss="https://idp.example", sub="okta|77", match_legacy=True
            )
            assert linked is not None and linked.id == carol_id
            assert linked.email == "carol@example.com"

    async def test_legacy_sub_only_identity_logs_in_when_check_disabled_despite_unverified_and_changed_email(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A deployment that disabled the verified-email check (its IdP never
        # emits the claim, e.g. an Okta org authorization server for
        # directory users) must keep logging a pre-existing sub-only identity
        # in — main did, by matching on sub alone regardless of email — even
        # though this account's email claim has since changed and is
        # unverified. Losing this would be both a lockout and, worse, a
        # silent fork into a brand-new "user"-role account.
        async with session_factory() as session:
            legacy = User(
                name="Legacy Admin",
                email="legacy-admin@example.com",
                role="admin",
                password_hash=None,
            )
            await UserStore().create(session, legacy)
            session.add(OidcIdentity(user_id=legacy.id, iss=None, sub="okta|legacy"))
            await session.commit()
            legacy_id = legacy.id

        token = {
            "userinfo": {
                "email": "legacy-admin-new-address@example.com",
                "email_verified": False,
                "sub": "okta|legacy",
                "name": "Legacy Admin",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(gateway_oidc_require_email_verified=False),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert response.status_code == 303

            user = await UserStore().get(session, legacy_id)
            assert user is not None
            assert user.role == "admin"
            assert user.email == "legacy-admin@example.com"

    async def test_identity_race_contention_maps_to_503(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A raced login is transient contention, not a rejected security
        # decision (that's OidcIdentityConflictError's 409) — it must not
        # surface as a generic 500, and it must be told apart from a 409 so
        # an operator can distinguish a retry storm from an attack signal.
        token = {
            "userinfo": {
                "email": "race@example.com",
                "email_verified": True,
                "sub": "okta|race-503",
                "name": "Race",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        class _AlwaysRacingStore:
            async def get_or_create_oidc_user(self, *args: object, **kwargs: object):
                raise OidcIdentityRaceError("raced twice in a row")

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=_AlwaysRacingStore(),  # type: ignore[arg-type]
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "unavailable"

    async def test_a_first_sign_in_the_edge_marks_as_refused_creates_no_account(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        token = {
            "userinfo": {
                "email": "far.away@example.com",
                "email_verified": True,
                "sub": "okta|far-away",
                "name": "Far",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            refused = await oidc_routes.oidc_callback(
                request=SimpleNamespace(  # type: ignore[arg-type]
                    session={},
                    headers={"x-amzn-waf-signup-refused": "country"},
                    client=None,
                ),
                background=BackgroundTasks(),
                config=_config(
                    gateway_signup_refused_header="x-amzn-waf-signup-refused"
                ),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert not session.in_transaction()
            stored = await UserStore().get_by_email(session, "far.away@example.com")
            identity = await UserStore().get_by_oidc_identity(
                session,
                iss="https://idp.example",
                sub="okta|far-away",
                match_legacy=True,
            )

        assert _sign_in_error(refused) == "signup_refused"
        assert stored is None
        assert identity is None

    async def test_a_verified_email_still_links_where_new_accounts_are_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            existing = User(
                name="Member",
                email="member@example.com",
                role="user",
                password_hash=hash_password("pw"),
                email_verified_at=datetime.now(UTC),
            )
            await UserStore().create(session, existing)
            await session.commit()
            existing_id = existing.id

        token = {
            "userinfo": {
                "email": "member@example.com",
                "email_verified": True,
                "sub": "okta|member-abroad",
                "name": "Member",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(  # type: ignore[arg-type]
                    session={},
                    headers={"x-amzn-waf-signup-refused": "country"},
                    client=None,
                ),
                background=BackgroundTasks(),
                config=_config(
                    gateway_signup_refused_header="x-amzn-waf-signup-refused"
                ),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert response.status_code == 303
            linked = await UserStore().get_by_oidc_identity(
                session,
                iss="https://idp.example",
                sub="okta|member-abroad",
                match_legacy=True,
            )
            assert linked is not None and linked.id == existing_id

    async def test_an_existing_account_signs_in_where_new_ones_are_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        token = {
            "userinfo": {
                "email": "traveller@example.com",
                "email_verified": True,
                "sub": "okta|traveller",
                "name": "Traveller",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))
        config = _config(gateway_signup_refused_header="x-amzn-waf-signup-refused")

        async with session_factory() as session:
            first = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, headers={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert first.status_code == 303
            again = await oidc_routes.oidc_callback(
                request=SimpleNamespace(  # type: ignore[arg-type]
                    session={},
                    headers={"x-amzn-waf-signup-refused": "country"},
                    client=None,
                ),
                background=BackgroundTasks(),
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert again.status_code == 303

    async def test_missing_email_claim_raises_401(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        token = {"userinfo": {"sub": "okta|123"}}  # no email
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "misconfigured"

    async def test_userinfo_upstream_failure_maps_to_502(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A token with no embedded userinfo forces the fallback HTTP call to
        # the provider's userinfo endpoint; that call failing is the IdP's
        # fault, not the caller's, and must not surface as an unhandled 500.
        monkeypatch.setattr(
            oidc_routes,
            "_client",
            lambda: _FakeClientNoUserinfoInToken(
                httpx.ConnectError("connection refused")
            ),
        )

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "unavailable"

    async def test_userinfo_non_json_response_maps_to_502(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A 200 whose body isn't JSON (a proxy or captive portal sitting in
        # front of the provider) fails in resp.json(), not raise_for_status()
        # — still the provider's fault, so still a 502.
        monkeypatch.setattr(
            oidc_routes,
            "_client",
            lambda: _FakeClientNoUserinfoInToken(
                json.JSONDecodeError("Expecting value", "<html>not json</html>", 0)
            ),
        )

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "unavailable"

    async def test_missing_userinfo_endpoint_maps_to_503(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A provider whose discovery document has no userinfo_endpoint (it's
        # optional in the OIDC spec — WorkOS's User Management surface is one
        # such provider) combined with a token carrying no usable claims
        # leaves nowhere to read claims from. That's a configuration mistake
        # for this deployment, not a transient upstream fault — 503, not
        # 500, since it's diagnosed precisely enough to name rather than
        # unanticipated, and not a 502 since the provider didn't misbehave.
        monkeypatch.setattr(
            oidc_routes,
            "_client",
            lambda: _FakeClientNoUserinfoInToken(KeyError("userinfo_endpoint")),
        )

        async with session_factory() as session:
            exc = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert _sign_in_error(exc) == "misconfigured"

    async def test_warm_after_sign_in_runs_in_background_and_cannot_fail_the_sign_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The warm-up task is queued in the background, so the sign-in succeeds
        # even if the warm-up would fail.
        token = {
            "userinfo": {
                "email": "warm@example.com",
                "email_verified": True,
                "sub": "okta|warm",
                "name": "Warm",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async def failing_warm(*_args: object, **_kwargs: object) -> None:
            raise Exception("warm-up failed")

        monkeypatch.setattr(oidc_routes, "warm_after_sign_in", failing_warm)

        background = BackgroundTasks()
        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=background,
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )

        assert response.status_code == 303
        # The sign-in succeeded even though warm-up would fail.
        async with session_factory() as session:
            user = await UserStore().get_by_email(session, "warm@example.com")
        assert user is not None

        assert len(background.tasks) == 1, "warm-up task should be queued"
        with pytest.raises(Exception, match="warm-up failed"):
            await background()
        async with session_factory() as session:
            user = await UserStore().get_by_email(session, "warm@example.com")
        assert user is not None, "user should still exist after warm-up failure"


class TestTheCallbackPlacesTheUserInATenant:
    """Sign-in provisions accounts, and an account with no membership can
    never sign in again (`gateway/auth.py` refuses to guess one). The callback
    binds tenant zero explicitly rather than letting `TenantScoped`'s fallback
    supply it — the same row today, but a decision rather than an accident.
    That is the `default_tenant` sign-up mode; `TestSignUpWithoutADefaultTenant`
    covers the others.
    """

    async def _memberships(
        self, session: AsyncSession, user_id: str
    ) -> list[TenantMember]:
        result = await session.execute(
            select(TenantMember).where(TenantMember.user_id == user_id)
        )
        return list(result.scalars().all())

    async def test_just_in_time_provisioning_creates_exactly_one_membership(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        token = {
            "userinfo": {
                "email": "jit@example.com",
                "email_verified": True,
                "sub": "okta|jit",
                "name": "Jit",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            user = await UserStore().get_by_email(session, "jit@example.com")
            assert user is not None
            memberships = await self._memberships(session, user.id)

        assert [m.tenant_id for m in memberships] == [TENANT_ZERO_ID]
        assert memberships[0].role == "member"

    @pytest.mark.parametrize(
        ("handoff", "referral", "source"),
        [
            (None, None, "web"),
            (None, "github", "web"),
            (
                {
                    "challenge": "c",
                    "state": "s",
                    "return_to": "http://127.0.0.1:5555/callback",
                },
                None,
                "console",
            ),
        ],
    )
    async def test_a_first_sign_in_is_reported_as_the_person_and_where_it_began(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        handoff: dict[str, str] | None,
        referral: str | None,
        source: str,
    ) -> None:
        """A sign-in Switch Console started is Console's, though the provider
        sends it back through the browser; the link that started it says
        where the person came from."""
        token = {
            "userinfo": {
                "email": f"reported-{source}-{referral}@example.com",
                "email_verified": True,
                "sub": f"okta|reported-{source}-{referral}",
                "name": "Reported",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))
        service, sink = recording_telemetry()
        monkeypatch.setattr(oidc_routes, "current_telemetry", lambda: service)
        request_session: dict[str, object] = {oidc_routes._STATE_SESSION_KEY: "st"}
        if handoff is not None:
            request_session[oidc_routes._HANDOFF_SESSION_KEY] = handoff
        if referral is not None:
            request_session[oidc_routes._REFERRAL_SESSION_KEY] = referral

        async with session_factory() as session:
            with attributed("web", person=None):
                await oidc_routes.oidc_callback(
                    request=SimpleNamespace(  # type: ignore[arg-type]
                        session=request_session,
                        query_params={"state": "st"},
                        client=None,
                    ),
                    background=BackgroundTasks(),
                    config=_config(),
                    session=session,
                    session_factory=session_factory,
                    user_store=UserStore(),
                    organization_directory=LocalDirectory(),
                    hosted=None,
                    client_lifecycle=_NO_LIFECYCLE,
                )
            user = await UserStore().get_by_email(session, token["userinfo"]["email"])
            assert user is not None

        assert sink.events("account_created") == [
            {
                "method": "oidc",
                "email_kind": "work",
                "with_invitation": False,
                "referral": referral or "none",
            }
        ]
        assert sink.events("signed_in") == [{"method": "oidc"}]
        assert {record.properties["source"] for record in sink.sent} == {source}
        assert {record.identity["user_id"] for record in sink.sent} == {
            service.person_ids(user.id).user_id  # type: ignore[union-attr]
        }
        # Taken with the sign-in, so a later one in this browser carries none.
        assert oidc_routes._REFERRAL_SESSION_KEY not in request_session

    async def test_linking_to_an_account_with_no_membership_repairs_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # An account that predates memberships: inserted directly, so it has
        # none. Linking is the only thing that reaches it, so if linking does
        # not give it one, nothing ever will.
        async with session_factory() as session:
            existing = User(
                name="Legacy",
                email="legacy@example.com",
                role="user",
                password_hash=hash_password("pw"),
                email_verified_at=datetime.now(UTC),
            )
            session.add(existing)
            await session.commit()
            user_id = existing.id

        token = {
            "userinfo": {
                "email": "legacy@example.com",
                "email_verified": True,
                "sub": "okta|legacy",
                "name": "Legacy",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            memberships = await self._memberships(session, user_id)

        assert [m.tenant_id for m in memberships] == [TENANT_ZERO_ID]

    async def test_linking_to_an_account_that_has_one_does_not_add_a_second(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Two memberships is as broken as none: resolution refuses to pick.
        async with session_factory() as session:
            existing = User(
                name="Member",
                email="member@example.com",
                role="user",
                password_hash=hash_password("pw"),
            )
            await UserStore().create(session, existing)
            await session.commit()
            user_id = existing.id

        token = {
            "userinfo": {
                "email": "member@example.com",
                "email_verified": True,
                "sub": "okta|member",
                "name": "Member",
            }
        }
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            memberships = await self._memberships(session, user_id)

        assert [m.tenant_id for m in memberships] == [TENANT_ZERO_ID]


def _verified_token(email: str, sub: str) -> dict:
    return {
        "userinfo": {
            "email": email,
            "email_verified": True,
            "sub": sub,
            "name": email.split("@", 1)[0],
        }
    }


async def _memberships(session: AsyncSession, user_id: str) -> list[TenantMember]:
    result = await session.execute(
        select(TenantMember).where(TenantMember.user_id == user_id)
    )
    return list(result.scalars().all())


class TestSignUpWithoutADefaultTenant:
    """In `open` and `invite_only` the callback places nobody: a new account
    arrives with no workspace and makes or accepts one itself. Tenant zero is
    an operator's workspace on such a server, not a lobby."""

    @pytest.mark.parametrize("mode", ["open", "invite_only"])
    async def test_a_new_account_has_no_membership_and_no_claim(
        self,
        mode: str,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        email = f"new-{mode.replace('_', '-')}@example.com"
        token = _verified_token(email, f"okta|new-{mode}")
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(gateway_signup_mode=mode),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            user = await UserStore().get_by_email(session, email)
            assert user is not None
            memberships = await _memberships(session, user.id)

        assert response.status_code == 303
        assert memberships == []
        set_cookie = response.headers.get("set-cookie")
        assert set_cookie is not None
        assert _tenant_claim(set_cookie) is None

    async def test_linking_a_verified_email_adds_no_membership(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            existing = User(
                name="Unplaced",
                email="unplaced@example.com",
                role="user",
                password_hash=hash_password("pw"),
                email_verified_at=datetime.now(UTC),
            )
            session.add(existing)
            await session.commit()
            user_id = existing.id

        token = _verified_token("unplaced@example.com", "okta|unplaced")
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(gateway_signup_mode="open"),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            identity = (
                await session.execute(
                    select(OidcIdentity).where(OidcIdentity.sub == "okta|unplaced")
                )
            ).scalar_one()
            memberships = await _memberships(session, user_id)

        assert identity.user_id == user_id
        assert memberships == []

    async def test_a_returning_account_lands_in_its_last_workspace(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        other = "oidc-returning-other"
        async with session_factory() as session:
            session.add(Tenant(id=other, slug=other, name=other))
            await session.flush()
            existing = User(
                name="Back",
                email="back@example.com",
                role="user",
                metadata_={"last_tenant_id": other},
            )
            session.add(existing)
            await session.flush()
            for tenant_id in (TENANT_ZERO_ID, other):
                session.add(
                    TenantMember(
                        tenant_id=tenant_id, user_id=existing.id, role="member"
                    )
                )
            await session.commit()

        token = _verified_token("back@example.com", "okta|back")
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))

        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(gateway_signup_mode="open"),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )

        set_cookie = response.headers.get("set-cookie")
        assert set_cookie is not None
        assert _tenant_claim(set_cookie) == other


class TestAuthConfigEndpoint:
    async def test_reports_enabled_oidc_and_label(self) -> None:
        config = _config(gateway_oidc_provider_label="Okta")
        result = await auth_config(app_urls=_NO_APPS, config=config)
        assert result.oidc_enabled is True
        assert result.password_login_enabled is True
        assert result.oidc_provider_label == "Okta"

    async def test_reports_disabled_when_unconfigured(self) -> None:
        config = _config(
            gateway_oidc_issuer_url=None,
            gateway_oidc_client_id=None,
            gateway_oidc_client_secret=None,
            gateway_oidc_scopes=None,
            gateway_password_login_enabled=False,
        )
        result = await auth_config(app_urls=_NO_APPS, config=config)
        assert result.oidc_enabled is False
        assert result.password_login_enabled is False

    @pytest.mark.parametrize("enabled", [False, True])
    async def test_reports_account_deletion_support(self, enabled: bool) -> None:
        result = await auth_config(
            app_urls=_NO_APPS, config=_config(gateway_allow_account_deletion=enabled)
        )
        assert result.account_deletion_enabled is enabled

    @pytest.mark.parametrize("enabled", [False, True])
    async def test_reports_test_account_reset_support(self, enabled: bool) -> None:
        result = await auth_config(
            app_urls=_NO_APPS, config=_config(gateway_allow_test_account_reset=enabled)
        )
        assert result.test_account_reset_enabled is enabled

    async def test_lists_the_client_apps_a_sign_in_may_land_in(self) -> None:
        none = await auth_config(app_urls=_NO_APPS, config=_config())
        assert none.client_app_urls == []

        listed = await auth_config(
            app_urls=_AppUrls(
                "http://localhost:5174/", "https://switch.example.com/playground/"
            ),
            config=_config(),
        )
        assert listed.client_app_urls == [
            "http://localhost:5174/",
            "https://switch.example.com/playground/",
        ]

    async def test_reports_the_signup_mode(self) -> None:
        result = await auth_config(
            app_urls=_NO_APPS, config=_config(gateway_signup_mode="invite_only")
        )
        assert result.signup_mode == "invite_only"

    async def test_reports_oidc_sign_up_screen_only_for_workos_authkit(self) -> None:
        generic = await auth_config(app_urls=_NO_APPS, config=_config())
        assert generic.oidc_sign_up_screen is False

        authkit = await auth_config(
            app_urls=_NO_APPS,
            config=_config(
                gateway_sign_in_provider="workos",
                workos_client_id="client_123",
                workos_api_key="sk_test_123",
                gateway_oidc_redirect_url="https://switch.example/gateway/auth/oidc/callback",
                gateway_oidc_issuer_url=None,
                gateway_oidc_client_id=None,
                gateway_oidc_client_secret=None,
                gateway_oidc_scopes=None,
            ),
        )
        assert authkit.oidc_sign_up_screen is True

    async def test_reports_who_signs_people_in(self) -> None:
        generic = await auth_config(app_urls=_NO_APPS, config=_config())
        assert generic.sign_in_provider == "oidc"

        authkit = await auth_config(
            app_urls=_NO_APPS,
            config=_config(
                gateway_sign_in_provider="workos",
                workos_client_id="client_123",
                workos_api_key="sk_test_123",
                gateway_oidc_redirect_url="https://switch.example/gateway/auth/oidc/callback",
                gateway_oidc_issuer_url=None,
                gateway_oidc_client_id=None,
                gateway_oidc_client_secret=None,
                gateway_oidc_scopes=None,
            ),
        )
        assert authkit.sign_in_provider == "workos"

        password_only = await auth_config(
            app_urls=_NO_APPS,
            config=_config(
                gateway_oidc_issuer_url=None,
                gateway_oidc_client_id=None,
                gateway_oidc_client_secret=None,
                gateway_oidc_scopes=None,
            ),
        )
        assert password_only.sign_in_provider is None


class _FakeAuthorize:
    """Stands in for the authlib OIDC client at the login."""

    def __init__(self) -> None:
        self.redirect_uris: list[str] = []

    async def authorize_redirect(
        self, _request: object, redirect_uri: str, **_params: str
    ) -> RedirectResponse:
        self.redirect_uris.append(redirect_uri)
        return RedirectResponse("https://idp.example/authorize", status_code=302)


class TestTheLoginStartsOnTheCallbacksHost:
    """The flow's state cookie must be on the host the provider returns to.

    A server serving its dashboard on its own address may still have a separate
    dashboard host that the identity provider returns to; a login begun on the
    server's own host is first sent there.
    """

    _CALLBACK = "https://switch-dashboard.example.com/gateway/auth/oidc/callback"

    def _client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        host: str,
        redirect_url: str | None,
    ) -> tuple[TestClient, _FakeAuthorize]:
        fake = _FakeAuthorize()
        monkeypatch.setattr(oidc_routes, "_client", lambda: fake)
        config = _config(gateway_oidc_redirect_url=redirect_url)
        gateway = FastAPI()
        gateway.include_router(oidc_routes.router)
        gateway.dependency_overrides[get_config] = lambda: config
        gateway.add_middleware(SessionMiddleware, secret_key="test")
        app = FastAPI()
        app.mount("/gateway", gateway)
        return TestClient(app, base_url=host, follow_redirects=False), fake

    def test_a_login_on_another_host_is_sent_to_the_callbacks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, fake = self._client(
            monkeypatch, "https://switch.example.com", self._CALLBACK
        )
        response = client.get("/gateway/auth/oidc/login")
        assert response.status_code == 302
        assert response.headers["location"] == (
            "https://switch-dashboard.example.com/gateway/auth/oidc/login"
            "?on_callback_host=1"
        )
        assert fake.redirect_uris == []

    def test_the_sign_ins_own_parameters_go_with_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Switch Console's hand-back to this computer, and a sign-in option,
        # must reach the host the sign-in really starts on.
        client, fake = self._client(
            monkeypatch, "https://switch.example.com", self._CALLBACK
        )
        response = client.get(
            "/gateway/auth/oidc/login",
            params={
                "provider": "google",
                "return_to": "http://127.0.0.1:5123/switch-sign-in",
                "state": "s" * 16,
                "challenge": "c" * 43,
            },
        )
        location = urlsplit(response.headers["location"])
        assert (location.netloc, location.path) == (
            "switch-dashboard.example.com",
            "/gateway/auth/oidc/login",
        )
        assert parse_qs(location.query) == {
            "provider": ["google"],
            "return_to": ["http://127.0.0.1:5123/switch-sign-in"],
            "state": ["s" * 16],
            "challenge": ["c" * 43],
            "on_callback_host": ["1"],
        }
        assert fake.redirect_uris == []

    def test_a_login_on_the_callbacks_host_starts_there(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, fake = self._client(
            monkeypatch, "https://switch-dashboard.example.com", self._CALLBACK
        )
        response = client.get("/gateway/auth/oidc/login")
        assert response.headers["location"] == "https://idp.example/authorize"
        assert fake.redirect_uris == [self._CALLBACK]

    def test_another_port_on_the_same_host_is_the_same_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A cookie is shared across ports, and a proxy may drop the port from
        # the Host header; sending the browser on would only loop.
        client, fake = self._client(
            monkeypatch,
            "http://localhost:8000",
            "http://localhost:3000/gateway/auth/oidc/callback",
        )
        client.get("/gateway/auth/oidc/login")
        assert fake.redirect_uris == [
            "http://localhost:3000/gateway/auth/oidc/callback"
        ]

    def test_a_proxy_rewriting_the_host_costs_one_hop_not_a_loop(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        client, fake = self._client(
            monkeypatch, "http://switch-core:8000", self._CALLBACK
        )
        with caplog.at_level("WARNING", logger=oidc_routes.__name__):
            response = client.get("/gateway/auth/oidc/login?on_callback_host=1")
        assert response.headers["location"] == "https://idp.example/authorize"
        assert fake.redirect_uris == [self._CALLBACK]
        assert "rewriting the Host header" in caplog.text

    def test_without_a_configured_callback_the_login_starts_where_it_is(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, fake = self._client(monkeypatch, "https://switch.example.com", None)
        client.get("/gateway/auth/oidc/login")
        assert fake.redirect_uris == [
            "https://switch.example.com/gateway/auth/oidc/callback"
        ]


_GOOGLE = {"id": "google", "label": "Google", "params": {"provider": "GoogleOAuth"}}
_VERIFIER = "v" * 43


class _FakeAuthorizeClient:
    """Records what the login route asks the provider for."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def authorize_redirect(
        self, _request: object, redirect_uri: str, **params: str
    ) -> str:
        self.calls.append({"redirect_uri": redirect_uri, **params})
        return "redirected"


def _login_request() -> SimpleNamespace:
    return SimpleNamespace(
        session={}, client=None, url_for=lambda _name: "https://gw/callback"
    )


def _came_back(request: SimpleNamespace, authorize: _FakeAuthorizeClient) -> None:
    """The provider sends the browser back with the state the login sent it."""
    request.query_params = {"state": authorize.calls[-1]["state"]}


class TestLoginOptionsAndHandoff:
    async def test_auth_config_lists_the_login_options(self) -> None:
        result = await auth_config(
            app_urls=_NO_APPS, config=_config(gateway_oidc_login_options=[_GOOGLE])
        )
        assert [(o.id, o.label) for o in result.oidc_login_options] == [
            ("google", "Google")
        ]
        assert result.oidc_browser_handoff is True

    def test_an_option_may_not_set_the_clients_own_parameters(self) -> None:
        with pytest.raises(ValueError, match="redirect_uri"):
            _config(
                gateway_oidc_login_options=[
                    {
                        "id": "x",
                        "label": "X",
                        "params": {"redirect_uri": "https://evil"},
                    }
                ]
            )

    async def test_an_option_sends_its_parameters_to_the_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: client)
        request = _login_request()
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=_config(gateway_oidc_login_options=[_GOOGLE]),
            provider="google",
        )
        # The state is the sign-in's own, kept to know its callback by.
        assert client.calls == [
            {
                "redirect_uri": "https://gw/callback",
                "state": request.session[oidc_routes._STATE_SESSION_KEY],
                "provider": "GoogleOAuth",
            }
        ]

    async def test_an_authkit_provider_is_refused_on_a_generic_oidc_server(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: client)
        with pytest.raises(HTTPException) as exc:
            await oidc_routes.oidc_login(
                request=_login_request(),  # type: ignore[arg-type]
                config=_config(),
                authkit_provider="GoogleOAuth",
            )
        assert exc.value.status_code == 400
        assert client.calls == []

    async def test_an_unknown_option_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeAuthorizeClient())
        with pytest.raises(HTTPException) as exc:
            await oidc_routes.oidc_login(
                request=_login_request(),  # type: ignore[arg-type]
                config=_config(),
                provider="google",
            )
        assert exc.value.status_code == 400

    @pytest.mark.parametrize(
        "return_to",
        [
            "https://127.0.0.1:5000/switch-sign-in",
            "http://evil.example:5000/switch-sign-in",
            "http://127.0.0.1/switch-sign-in",
            "http://127.0.0.1:5000/elsewhere",
            "http://user@127.0.0.1:5000/switch-sign-in",
            "http://127.0.0.1:5000/switch-sign-in?next=x",
        ],
    )
    async def test_the_code_only_goes_back_to_this_computer(
        self, monkeypatch: pytest.MonkeyPatch, return_to: str
    ) -> None:
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeAuthorizeClient())
        with pytest.raises(HTTPException) as exc:
            await oidc_routes.oidc_login(
                request=_login_request(),  # type: ignore[arg-type]
                config=_config(),
                return_to=return_to,
                state="s" * 32,
                challenge=challenge_of(_VERIFIER),
            )
        assert exc.value.status_code == 400

    @pytest.mark.parametrize(
        "return_to",
        [
            # A lookalike host, and the app's host inside another's path.
            "https://switch.example.com.evil.example/playground/",
            "https://evil.example/switch.example.com/playground/",
            # Another scheme or port than the app's.
            "http://switch.example.com/playground/",
            "https://switch.example.com:8443/playground/",
            # The right host, outside the app's address.
            "https://switch.example.com/",
            "https://switch.example.com/admin",
            "https://switch.example.com/playgroundx/",
            "https://switch.example.com/playground/../admin",
            # A query, a fragment or a user: the code is added as the query.
            "https://switch.example.com/playground/?next=x",
            "https://switch.example.com/playground/#x",
            "https://user@switch.example.com/playground/",
        ],
    )
    async def test_the_code_only_goes_to_an_installed_apps_own_pages(
        self, monkeypatch: pytest.MonkeyPatch, return_to: str
    ) -> None:
        _installed(monkeypatch, "https://switch.example.com/playground/")
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeAuthorizeClient())
        with pytest.raises(HTTPException) as exc:
            await oidc_routes.oidc_login(
                request=_login_request(),  # type: ignore[arg-type]
                config=_config(),
                return_to=return_to,
                state="s" * 32,
                challenge=challenge_of(_VERIFIER),
            )
        assert exc.value.status_code == 400

    async def test_an_installed_apps_page_takes_the_code_and_trades_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _installed(monkeypatch, "https://switch.example.com/playground/")
        config = _config()
        request = _login_request()
        authorize = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: authorize)
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=config,
            return_to="https://switch.example.com/playground/design/r1",
            state="s" * 32,
            challenge=challenge_of(_VERIFIER),
        )
        _came_back(request, authorize)
        token = _verified_token("app@example.com", "okta|app")
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))
        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=request,  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            assert response.headers.get("set-cookie") is None
            location = response.headers["location"]
            assert location.startswith(
                "https://switch.example.com/playground/design/r1?code="
            )
            code = httpx.URL(location).params["code"]
            exchanged = await oidc_routes.oidc_exchange(
                req=oidc_routes.HandoffExchange(code=code, verifier=_VERIFIER),
                request=request,  # type: ignore[arg-type]
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
            )
        set_cookie = exchanged.headers.get("set-cookie")
        assert set_cookie is not None and "switch_auth=" in set_cookie
        assert "domain=" not in set_cookie.lower()

    async def test_a_handed_back_sign_in_trades_its_code_for_a_session(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = _config()
        request = _login_request()
        authorize = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: authorize)
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=config,
            return_to="http://127.0.0.1:5000/switch-sign-in",
            state="s" * 32,
            challenge=challenge_of(_VERIFIER),
        )
        _came_back(request, authorize)
        token = _verified_token("hand@example.com", "okta|hand")
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))
        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=request,  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            # No cookie in the browser: the code goes back to the app.
            assert response.headers.get("set-cookie") is None
            location = response.headers["location"]
            assert location.startswith("http://127.0.0.1:5000/switch-sign-in?code=")
            assert f"state={'s' * 32}" in location
            code = httpx.URL(location).params["code"]

            wrong = oidc_routes.HandoffExchange(code=code, verifier="w" * 43)
            with pytest.raises(HTTPException):
                await oidc_routes.oidc_exchange(
                    req=wrong,
                    request=request,  # type: ignore[arg-type]
                    config=config,
                    session=session,
                    session_factory=session_factory,
                    user_store=UserStore(),
                )
            exchanged = await oidc_routes.oidc_exchange(
                req=oidc_routes.HandoffExchange(code=code, verifier=_VERIFIER),
                request=request,  # type: ignore[arg-type]
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
            )
        set_cookie = exchanged.headers.get("set-cookie")
        assert set_cookie is not None and "switch_auth=" in set_cookie
        # No telemetry wired here, so no id to hand Console.
        assert json.loads(exchanged.body)["telemetry_user_id"] is None

    async def test_a_handed_back_sign_in_carries_the_persons_telemetry_id(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """So Switch Console reports a sign-in it took through the browser
        under the person's id from the first event, as it does a password one."""
        config = _config()
        request = _login_request()
        service, _ = recording_telemetry()
        monkeypatch.setattr(gw_deps, "current_telemetry", lambda: service)
        authorize = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: authorize)
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=config,
            return_to="http://127.0.0.1:5000/switch-sign-in",
            state="s" * 32,
            challenge=challenge_of(_VERIFIER),
        )
        _came_back(request, authorize)
        token = _verified_token("handid@example.com", "okta|handid")
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(token))
        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=request,  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
            code = httpx.URL(response.headers["location"]).params["code"]
            exchanged = await oidc_routes.oidc_exchange(
                req=oidc_routes.HandoffExchange(code=code, verifier=_VERIFIER),
                request=request,  # type: ignore[arg-type]
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
            )
            user = await UserStore().get_by_email(session, "handid@example.com")
            assert user is not None

        ids = service.person_ids(user.id)
        assert ids is not None
        assert json.loads(exchanged.body)["telemetry_user_id"] == ids.user_id

    @pytest.mark.parametrize(
        ("sent", "kept"), [("social_media", "social_media"), ("a-blog.example", None)]
    )
    async def test_starting_a_sign_in_keeps_where_its_link_came_from(
        self, monkeypatch: pytest.MonkeyPatch, sent: str, kept: str | None
    ) -> None:
        """Only a category the dashboard reads a link into, never the link."""
        request = _login_request()
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeAuthorizeClient())
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=_config(),
            referral=sent,
        )
        assert request.session.get(oidc_routes._REFERRAL_SESSION_KEY) == kept


class _RefusingClient:
    """An authlib client whose exchange fails as the provider said."""

    def __init__(self, error: str) -> None:
        self._error = error

    async def authorize_access_token(self, _request: object) -> dict:
        raise OAuthError(error=self._error)


class TestWhereAGenericSignInLands:
    _TOKEN = {
        "userinfo": {
            "email": "lands@example.com",
            "email_verified": True,
            "sub": "okta|lands",
            "name": "Lands",
        }
    }

    async def test_it_lands_where_the_sign_in_was_asked_to(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(self._TOKEN))
        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(
                    session={"oidc_next": "/rooms?tab=all", "oidc_state": "st"},
                    query_params={"state": "st"},
                    client=None,
                ),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(frontend_base_url="https://ui.example.com"),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
        assert response.headers["location"] == "https://ui.example.com/rooms?tab=all"

    async def test_the_login_keeps_only_a_place_on_the_dashboard(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: client)
        request = _login_request()
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=_config(),
            next="//elsewhere.example.com/",
        )
        assert "oidc_next" not in request.session
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=_config(),
            next="/\t/elsewhere.example.com/",
        )
        assert "oidc_next" not in request.session
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=_config(),
            next="/agents/a1",
        )
        assert request.session["oidc_next"] == "/agents/a1"

    async def _signed_in_from(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session_factory: async_sessionmaker[AsyncSession],
        config: SwitchConfig,
        next_value: str,
    ) -> RedirectResponse:
        """A sign-in started with `next_value`, signed in at the provider."""
        authorize = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: authorize)
        request = _login_request()
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=config,
            next=next_value,
        )
        _came_back(request, authorize)
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(self._TOKEN))
        async with session_factory() as session:
            return await oidc_routes.oidc_callback(
                request=request,  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )

    async def test_one_started_from_a_client_app_lands_back_in_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _installed(monkeypatch, "http://localhost:5174/")
        config = _config(frontend_base_url="https://ui.example.com")
        response = await self._signed_in_from(
            monkeypatch,
            session_factory,
            config,
            "http://localhost:5174/designs/d1?tab=chat#top",
        )
        assert response.headers["location"] == (
            "http://localhost:5174/designs/d1?tab=chat"
        )
        assert "switch_auth=" in response.headers["set-cookie"]

    @pytest.mark.parametrize(
        "next_value",
        [
            "http://localhost:5175/",
            "https://localhost:5174/",
            "http://localhost:5174.evil.example/",
            "http://evil.example/",
        ],
    )
    async def test_an_address_in_no_configured_client_app_lands_on_the_dashboards_home(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        next_value: str,
    ) -> None:
        _installed(monkeypatch, "http://localhost:5174/")
        config = _config(frontend_base_url="https://ui.example.com")
        response = await self._signed_in_from(
            monkeypatch, session_factory, config, next_value
        )
        assert response.headers["location"] == "https://ui.example.com/"

    async def test_a_refusal_of_one_from_a_client_app_lands_on_sign_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """On the dashboard's sign-in page, saying why, with the app's address
        (which the page ignores)."""
        _installed(monkeypatch, "http://localhost:5174/")
        config = _config()
        authorize = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: authorize)
        request = _login_request()
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=config,
            next="http://localhost:5174/designs",
        )
        _came_back(request, authorize)
        monkeypatch.setattr(
            oidc_routes, "_client", lambda: _RefusingClient("access_denied")
        )
        async with session_factory() as session:
            response = await self._callback(request, config, session, session_factory)
        location = urlsplit(response.headers["location"])
        assert location.path == "/login"
        assert parse_qs(location.query) == {
            "sign_in_error": ["cancelled"],
            "next": ["http://localhost:5174/designs"],
        }

    @pytest.mark.parametrize(
        ("error", "code"),
        [
            ("access_denied", "cancelled"),
            ("mismatching_state", "expired"),
            ("invalid_grant", "refused"),
        ],
    )
    async def test_a_provider_refusal_lands_on_sign_in_saying_why(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        error: str,
        code: str,
    ) -> None:
        monkeypatch.setattr(oidc_routes, "_client", lambda: _RefusingClient(error))
        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=SimpleNamespace(session={}, client=None),  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=_config(),
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
        assert _sign_in_error(response) == code
        assert response.headers.get("set-cookie") is None

    async def test_a_refusal_of_a_sign_in_console_started_goes_back_to_console(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rather than to the dashboard, where Console would wait on it."""
        config = _config()
        request = _login_request()
        authorize = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: authorize)
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=config,
            return_to="http://127.0.0.1:5000/switch-sign-in",
            state="s" * 32,
            challenge=challenge_of(_VERIFIER),
        )
        _came_back(request, authorize)
        monkeypatch.setattr(
            oidc_routes, "_client", lambda: _RefusingClient("access_denied")
        )
        async with session_factory() as session:
            response = await oidc_routes.oidc_callback(
                request=request,  # type: ignore[arg-type]
                background=BackgroundTasks(),
                config=config,
                session=session,
                session_factory=session_factory,
                user_store=UserStore(),
                organization_directory=LocalDirectory(),
                hosted=None,
                client_lifecycle=_NO_LIFECYCLE,
            )
        location = urlsplit(response.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == (
            "http://127.0.0.1:5000/switch-sign-in"
        )
        assert parse_qs(location.query) == {"error": ["cancelled"], "state": ["s" * 32]}
        assert response.headers.get("set-cookie") is None

    async def _console_sign_in(
        self, monkeypatch: pytest.MonkeyPatch, config: SwitchConfig
    ) -> tuple[SimpleNamespace, _FakeAuthorizeClient]:
        """A sign-in Switch Console started in this browser, still in progress."""
        request = _login_request()
        authorize = _FakeAuthorizeClient()
        monkeypatch.setattr(oidc_routes, "_client", lambda: authorize)
        await oidc_routes.oidc_login(
            request=request,  # type: ignore[arg-type]
            config=config,
            return_to="http://127.0.0.1:5000/switch-sign-in",
            state="s" * 32,
            challenge=challenge_of(_VERIFIER),
        )
        return request, authorize

    async def _callback(
        self,
        request: SimpleNamespace,
        config: SwitchConfig,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> RedirectResponse:
        return await oidc_routes.oidc_callback(
            request=request,  # type: ignore[arg-type]
            background=BackgroundTasks(),
            config=config,
            session=session,
            session_factory=session_factory,
            user_store=UserStore(),
            organization_directory=LocalDirectory(),
            hosted=None,
            client_lifecycle=_NO_LIFECYCLE,
        )

    async def test_another_sign_in_failing_leaves_consoles_alone(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A callback for another sign-in in this browser (an older tab, the
        Back button) that fails lands on the dashboard's sign-in page, and the
        sign-in Console is waiting on goes on: its own callback still goes
        back to it."""
        config = _config()
        request, authorize = await self._console_sign_in(monkeypatch, config)
        request.query_params = {"state": "another-sign-in"}
        monkeypatch.setattr(
            oidc_routes, "_client", lambda: _RefusingClient("mismatching_state")
        )
        async with session_factory() as session:
            other = await self._callback(request, config, session, session_factory)
            assert _sign_in_error(other) == "expired"

            _came_back(request, authorize)
            monkeypatch.setattr(
                oidc_routes, "_client", lambda: _FakeClient(self._TOKEN)
            )
            own = await self._callback(request, config, session, session_factory)
        assert own.headers["location"].startswith(
            "http://127.0.0.1:5000/switch-sign-in?code="
        )
        assert own.headers.get("set-cookie") is None

    async def test_another_sign_in_finishing_is_not_handed_to_console(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One that finishes signs this browser in, as a sign-in started here
        would, rather than handing Console a code for a sign-in it didn't
        start; Console's own is left to finish."""
        config = _config()
        request, _ = await self._console_sign_in(monkeypatch, config)
        request.query_params = {"state": "another-sign-in"}
        monkeypatch.setattr(oidc_routes, "_client", lambda: _FakeClient(self._TOKEN))
        async with session_factory() as session:
            other = await self._callback(request, config, session, session_factory)
        assert other.headers["location"] == "/"
        assert "switch_auth=" in (other.headers.get("set-cookie") or "")
        assert request.session[oidc_routes._HANDOFF_SESSION_KEY]["state"] == "s" * 32

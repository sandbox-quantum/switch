"""Signing in through WorkOS AuthKit: the gateway's sign-in routes with
`GATEWAY_SIGN_IN_PROVIDER=workos`, end to end over HTTP, against real
Postgres and a stand-in for WorkOS."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware

import switch_core.gateway.oidc_routes as oidc_routes
from switch_core.config import WORKOS_IDENTITY_ISSUER, SwitchConfig
from switch_core.db.audit import OrganizationAuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    IdentitySession,
    OidcIdentity,
    Organization,
    OrganizationAuditEvent,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.identity_session_store import IdentitySessionStore
from switch_core.db.stores.organization_store import (
    OrganizationSlugTaken,
    OrganizationStore,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import authkit_sign_in
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import decode_jwt
from switch_core.logging_context import structured_fields
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.organization_directory import (
    DirectoryMembership,
    DirectoryOrganization,
    DirectoryUnavailable,
    LocalDirectory,
)
from switch_core.plugins.urls import InstalledAppUrls
from switch_core.security_events import LOGGER_NAME as SECURITY_LOGGER_NAME
from switch_core.workos_authkit import AuthKit
from tests.switch_core.gateway.test_organization_directory_routes import (
    _FailingLifecycle,
)
from tests.switch_core.gateway.test_organization_routes import _FakeClientLifecycle

API = "https://api.workos.example.test"
CLIENT_ID = "client_SWITCH"
CALLBACK = "http://switch.example.test/gateway/auth/oidc/callback"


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
        gateway_sign_in_provider="workos",
        workos_client_id=CLIENT_ID,
        workos_api_key="workos-api-key-placeholder",  # gitleaks:allow
        workos_api_url=API,
        gateway_oidc_redirect_url=CALLBACK,
        gateway_signup_mode="open",
    )
    base.update(overrides)
    return SwitchConfig(**base)  # type: ignore[arg-type]


def _access_token(session_id: str) -> str:
    return jwt.encode(
        {"sub": "ignored", "sid": session_id, "exp": 4_000_000_000},
        "test-signing-key-long-enough-for-hs256",
        algorithm="HS256",
    )


class _WorkOS:
    """Stands in for WorkOS's authenticate endpoint, and for updating a
    user."""

    def __init__(self) -> None:
        self.user = {
            "id": "user_ADA",
            "email": "ada@example.test",
            "email_verified": True,
            "first_name": "Ada",
            "last_name": "Lovelace",
        }
        self.session_id = "session_ONE"
        self.impersonator: dict[str, str] | None = None
        self.status = 200
        self.body: dict[str, object] | None = None
        self.exchanged: list[dict[str, object]] = []
        # The organization the sign-in is for, as WorkOS answers it.
        self.organization_id: str | None = None
        # Each invitation token WorkOS knows, and the organization it is to.
        self.invitations: dict[str, str | None] = {}
        self.invitation_status = 200
        # Each update of a user: their WorkOS id and the body sent.
        self.updates: list[tuple[str, dict[str, object]]] = []
        self.update_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        invitation = request.url.path.removeprefix(
            "/user_management/invitations/by_token/"
        )
        if invitation != request.url.path:
            if self.invitation_status != 200:
                return httpx.Response(self.invitation_status, json={})
            if invitation not in self.invitations:
                return httpx.Response(404, json={"message": "Invitation not found"})
            return httpx.Response(
                200,
                json={
                    "id": "invitation_ONE",
                    "organization_id": self.invitations[invitation],
                },
            )
        updated = request.url.path.removeprefix("/user_management/users/")
        if updated != request.url.path:
            assert request.method == "PUT"
            self.updates.append((updated, json.loads(request.content)))
            return httpx.Response(self.update_status, json={"id": updated})
        assert request.url.path == "/user_management/authenticate"
        body = json.loads(request.content)
        self.exchanged.append(body)
        if self.status != 200:
            return httpx.Response(self.status, json=self.body or {})
        answer: dict[str, object] = {
            "user": self.user,
            "organization_id": self.organization_id,
            "access_token": _access_token(self.session_id),
            "refresh_token": "refresh-placeholder",
        }
        if self.impersonator is not None:
            answer["impersonator"] = self.impersonator
        return httpx.Response(200, json=answer)


class _AppUrls(InstalledAppUrls):
    """The URLs installed apps are served at, as `apps/urls.py` answers them."""

    def __init__(self, *urls: str) -> None:
        self._listed = urls

    async def urls(self) -> tuple[str, ...]:
        return self._listed


def _installed(monkeypatch: pytest.MonkeyPatch, *urls: str) -> None:
    """Apps served at `urls` are installed, as sign-in reads them."""
    monkeypatch.setitem(gw_deps._state, "app_urls", _AppUrls(*urls))


@pytest.fixture(autouse=True)
def _no_apps_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch)


def _app(
    session_factory: async_sessionmaker[AsyncSession],
    workos: _WorkOS,
    config: SwitchConfig,
    directory: object = None,
    lifecycle: object = None,
) -> FastAPI:
    async def _session_dep():
        async with session_factory() as session:
            yield session

    gateway = FastAPI()
    gateway.include_router(oidc_routes.router)
    gateway.dependency_overrides[gw_deps.get_config] = lambda: config
    gateway.dependency_overrides[gw_deps.get_system_session] = _session_dep
    gateway.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    gateway.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    gateway.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: (
        _FakeClientLifecycle(session_factory) if lifecycle is None else lifecycle
    )
    gateway.dependency_overrides[gw_deps.get_organization_directory] = (
        LocalDirectory if directory is None else (lambda: directory)
    )
    gateway.add_middleware(SessionMiddleware, secret_key="test")
    # No cloud machines here, so a sign-in warms none.
    gateway.state.hosted_controller_settings = None
    gateway.state.authkit = AuthKit(
        httpx.AsyncClient(transport=httpx.MockTransport(workos.handler)),
        "workos-api-key-placeholder",  # gitleaks:allow
        API,
        CLIENT_ID,
    )
    app = FastAPI()
    app.mount("/gateway", gateway)
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://switch.example.test",
        follow_redirects=False,
    )


async def _start(client: httpx.AsyncClient, query: str = "") -> dict[str, str]:
    response = await client.get(f"/gateway/auth/oidc/login{query}")
    assert response.status_code == 302, response.text
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        f"{API}/user_management/authorize"
    )
    return {key: values[0] for key, values in parse_qs(location.query).items()}


async def _come_back(
    client: httpx.AsyncClient, authorize: dict[str, str], code: str = "the-code"
) -> httpx.Response:
    return await client.get(
        "/gateway/auth/oidc/callback",
        params={"code": code, "state": authorize["state"]},
    )


def _sign_in_error(response: httpx.Response) -> str | None:
    location = urlsplit(response.headers["location"])
    if location.path != "/login":
        return None
    return parse_qs(location.query).get("sign_in_error", [None])[0]


async def _signed_in_as(
    session_factory: async_sessionmaker[AsyncSession], response: httpx.Response
) -> tuple[User, IdentitySession]:
    claims = decode_jwt(response.cookies["switch_auth"], _config().keyring)
    async with session_factory() as session:
        user = await session.get(User, claims["sub"])
        row = await session.get(IdentitySession, claims["isid"])
    assert user is not None and row is not None
    return user, row


class TestStartingASignIn:
    async def test_it_goes_to_authkit_with_pkce_and_comes_back_here(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client)
        assert authorize["client_id"] == CLIENT_ID
        assert authorize["provider"] == "authkit"
        assert authorize["redirect_uri"] == CALLBACK
        assert authorize["response_type"] == "code"
        assert authorize["code_challenge_method"] == "S256"
        assert len(authorize["state"]) >= 32

    async def test_what_workos_sends_to_the_initiate_login_uri_is_passed_on(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(
                client,
                "?invitation_token=Inv1te_Token&organization_id=org_INVITED"
                "&login_hint=ada%40example.test",
            )
        assert authorize["invitation_token"] == "Inv1te_Token"
        assert authorize["organization_id"] == "org_INVITED"
        assert authorize["login_hint"] == "ada@example.test"

    async def test_an_invitation_alone_is_sent_on_with_its_organization(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """AuthKit signs the person in to the organization they were invited
        to, rather than asking which of theirs to continue with."""
        workos = _WorkOS()
        workos.invitations["Inv1te_Token"] = "org_INVITED"
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            authorize = await _start(client, "?invitation_token=Inv1te_Token")
        assert authorize["invitation_token"] == "Inv1te_Token"
        assert authorize["organization_id"] == "org_INVITED"

    async def test_an_invitation_to_no_organization_is_sent_on_as_it_came(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        workos.invitations["Inv1te_Token"] = None
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            authorize = await _start(client, "?invitation_token=Inv1te_Token")
        assert authorize["invitation_token"] == "Inv1te_Token"
        assert "organization_id" not in authorize

    async def test_an_invitation_workos_cannot_read_is_sent_on_as_it_came(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AuthKit still takes the invitation, and asks which organization."""
        workos = _WorkOS()
        workos.invitation_status = 500
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            authorize = await _start(client, "?invitation_token=Inv1te_Token")
        assert authorize["invitation_token"] == "Inv1te_Token"
        assert "organization_id" not in authorize
        [record] = [r for r in caplog.records if "which organization" in r.message]
        assert record.levelname == "WARNING"

    async def test_a_login_hint_any_address_can_be_is_passed_on(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(
                client, "?login_hint=o%27brien%2Bx%3Dy%40example.test"
            )
        assert authorize["login_hint"] == "o'brien+x=y@example.test"

    async def test_a_malformed_forwarded_value_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            response = await client.get(
                "/gateway/auth/oidc/login", params={"organization_id": "org 1"}
            )
        assert response.status_code == 400

    async def test_screen_hint_is_forwarded_to_authkit(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            sign_up = await _start(client, "?screen_hint=sign-up")
            sign_in = await _start(client, "?screen_hint=sign-in")
            bad = await client.get(
                "/gateway/auth/oidc/login", params={"screen_hint": "reset"}
            )
        assert sign_up["screen_hint"] == "sign-up"
        assert sign_in["screen_hint"] == "sign-in"
        assert bad.status_code == 400

    @pytest.mark.parametrize(
        "provider", ["GoogleOAuth", "GitHubOAuth", "MicrosoftOAuth", "AppleOAuth"]
    )
    async def test_an_authkit_provider_goes_straight_to_that_identity_provider(
        self, session_factory: async_sessionmaker[AsyncSession], provider: str
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, f"?authkit_provider={provider}")
        assert authorize["provider"] == provider
        assert authorize["redirect_uri"] == CALLBACK
        assert authorize["code_challenge_method"] == "S256"

    @pytest.mark.parametrize(
        "provider", ["authkit", "google", "GoogleOAuth ", "OktaSAML", "x" * 200]
    )
    async def test_an_authkit_provider_off_the_list_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession], provider: str
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            response = await client.get(
                "/gateway/auth/oidc/login", params={"authkit_provider": provider}
            )
        assert response.status_code == 400

    async def test_there_are_no_login_options(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            response = await client.get("/gateway/auth/oidc/login?provider=google")
        assert response.status_code == 400


class TestCompletingASignIn:
    async def test_a_first_sign_in_makes_the_account_and_records_the_session(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            authorize = await _start(client)
            response = await _come_back(client, authorize)

        assert response.status_code == 303
        assert response.headers["location"] == "/"
        user, row = await _signed_in_as(session_factory, response)
        assert (user.email, user.name, user.password_hash) == (
            "ada@example.test",
            "Ada Lovelace",
            None,
        )
        assert (
            row.user_id,
            row.provider,
            row.provider_user_id,
            row.session_id,
        ) == (user.id, "workos", "user_ADA", "session_ONE")
        # Kept for acting in the person's organization, and only encrypted.
        assert "refresh-placeholder" not in row.encrypted_refresh_token
        assert (
            _config().keyring.decrypt(row.encrypted_refresh_token)
            == "refresh-placeholder"
        )
        async with session_factory() as session:
            identity = await session.scalar(
                select(OidcIdentity).where(OidcIdentity.user_id == user.id)
            )
        assert identity is not None
        assert (identity.iss, identity.sub) == (WORKOS_IDENTITY_ISSUER, "user_ADA")
        # The code was exchanged with the verifier behind the challenge.
        [exchange] = workos.exchanged
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(str(exchange["code_verifier"]).encode()).digest()
            )
            .rstrip(b"=")
            .decode()
        )
        assert challenge == authorize["code_challenge"]
        assert exchange["code"] == "the-code"
        assert exchange["client_id"] == CLIENT_ID

    async def test_a_first_sign_in_writes_the_account_onto_the_workos_user(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)
        assert workos.updates == [
            ("user_ADA", {"metadata": {"switch_user_id": user.id}})
        ]

    async def test_a_workos_user_carrying_the_account_already_is_not_written_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            first = await _come_back(client, await _start(client))
            user, _ = await _signed_in_as(session_factory, first)
            workos.user = {**workos.user, "metadata": {"switch_user_id": user.id}}
            workos.updates.clear()
            again = await _come_back(client, await _start(client))
        assert again.status_code == 303 and _sign_in_error(again) is None
        assert workos.updates == []

    async def test_a_workos_user_carrying_another_account_is_corrected(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        workos.user = {**workos.user, "metadata": {"switch_user_id": "someone-else"}}
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)
        assert workos.updates == [
            ("user_ADA", {"metadata": {"switch_user_id": user.id}})
        ]

    async def test_a_write_workos_refuses_does_not_fail_the_sign_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        workos = _WorkOS()
        workos.update_status = 403
        app = _app(session_factory, workos, _config())
        with caplog.at_level(logging.WARNING, logger=authkit_sign_in.__name__):
            async with _client(app) as client:
                response = await _come_back(client, await _start(client))
        assert response.status_code == 303 and _sign_in_error(response) is None
        user, _ = await _signed_in_as(session_factory, response)
        assert len(workos.updates) == 1
        assert any(
            f"Could not write Switch user {user.id} onto WorkOS user user_ADA"
            in record.getMessage()
            for record in caplog.records
        )

    async def test_signing_in_again_on_the_same_session_is_the_same_record(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            first = await _come_back(client, await _start(client))
            again = await _come_back(client, await _start(client))
        (ada, first_row), (same, again_row) = (
            await _signed_in_as(session_factory, first),
            await _signed_in_as(session_factory, again),
        )
        assert ada.id == same.id
        assert first_row.id == again_row.id

    async def test_a_session_handed_out_again_after_it_ended_is_a_new_record(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            first = await _come_back(client, await _start(client))
            _, first_row = await _signed_in_as(session_factory, first)
            async with session_factory() as session:
                await IdentitySessionStore().end(
                    session, [first_row.id], datetime.now(UTC)
                )
                await session.commit()
            again = await _come_back(client, await _start(client))
        _, again_row = await _signed_in_as(session_factory, again)
        assert again_row.id != first_row.id

    async def test_lands_where_it_was_asked_to_on_the_dashboards_own_host(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(
            session_factory,
            _WorkOS(),
            _config(frontend_base_url="https://dashboard.example.test"),
        )
        async with _client(app) as client:
            authorize = await _start(client, "?next=%2Frooms%2Fr1%3Ftab%3Ddocuments")
            response = await _come_back(client, authorize)
        assert response.headers["location"] == (
            "https://dashboard.example.test/rooms/r1?tab=documents"
        )

    @pytest.mark.parametrize(
        "next_value",
        [
            "https://elsewhere.example.test/",
            "//elsewhere.example.test/x",
            "/\\elsewhere",
            "rooms",
            # A browser drops a tab from an address: this is //elsewhere.
            "/\t/elsewhere.example.test",
            "/\x00/elsewhere.example.test",
            # On this host, but not one of the dashboard's pages.
            "/gateway/auth/oidc/login",
        ],
    )
    async def test_a_landing_place_off_the_dashboard_lands_on_its_home(
        self, session_factory: async_sessionmaker[AsyncSession], next_value: str
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            response = await client.get(
                "/gateway/auth/oidc/login", params={"next": next_value}
            )
            authorize = {
                key: values[0]
                for key, values in parse_qs(
                    urlsplit(response.headers["location"]).query
                ).items()
            }
            landed = await _come_back(client, authorize)
        assert landed.headers["location"] == "/"

    async def test_one_started_from_a_client_app_lands_back_in_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _installed(monkeypatch, "https://switch.example.test/playground/")
        app = _app(
            session_factory,
            _WorkOS(),
            _config(frontend_base_url="https://dashboard.example.test"),
        )
        async with _client(app) as client:
            authorize = await _start(
                client,
                "?"
                + urlencode(
                    {"next": "https://switch.example.test/playground/designs?d=1"}
                ),
            )
            response = await _come_back(client, authorize)
        assert response.headers["location"] == (
            "https://switch.example.test/playground/designs?d=1"
        )
        assert "switch_auth" in response.cookies

    @pytest.mark.parametrize(
        "next_value",
        [
            "https://switch.example.test/playgroundevil/",
            "https://switch.example.test/playground/../admin",
            "https://switch.example.test/playground/%2e%2e/admin",
            "https://user@switch.example.test/playground/",
            "https://switch.example.test:8443/playground/",
        ],
    )
    async def test_an_address_in_no_configured_client_app_lands_on_the_dashboards_home(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        next_value: str,
    ) -> None:
        _installed(monkeypatch, "https://switch.example.test/playground/")
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, "?" + urlencode({"next": next_value}))
            response = await _come_back(client, authorize)
        assert response.headers["location"] == "/"

    async def test_two_sign_ins_in_one_browser_each_finish(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            first = await _start(client, "?next=%2Frooms")
            second = await _start(client, "?next=%2Fagents")
            assert (await _come_back(client, second)).headers["location"] == "/agents"
            assert (await _come_back(client, first)).headers["location"] == "/rooms"

    async def test_an_unverified_address_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        workos.user["email_verified"] = False
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert _sign_in_error(response) == "email_unverified"
        assert "switch_auth" not in response.cookies

    async def test_an_impersonated_sign_in_is_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Logged by the WorkOS user impersonated, never by who did it."""
        caplog.set_level(logging.WARNING)
        workos = _WorkOS()
        workos.impersonator = {"email": "support@example.test", "reason": "debug"}
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert _sign_in_error(response) == "impersonation"
        assert "Refused a WorkOS impersonation of user" in caplog.text
        assert "support@example.test" not in caplog.text
        async with session_factory() as session:
            assert await UserStore().get_by_email(session, "ada@example.test") is None

    async def test_a_code_workos_refuses_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        workos.status = 400
        workos.body = {"error": "invalid_grant"}
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert _sign_in_error(response) == "refused"

    async def test_workos_failing_is_unavailable(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        workos.status = 503
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert _sign_in_error(response) == "unavailable"

    async def test_one_sent_straight_to_an_identity_provider_is_handed_back_too(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(
                client, f"{_FROM_CONSOLE}&authkit_provider=GitHubOAuth"
            )
            handed = _back_at_console(await _come_back(client, authorize))
            exchanged = await client.post(
                "/gateway/auth/oidc/exchange",
                json={"code": handed["code"], "verifier": _CONSOLE_VERIFIER},
            )
        assert authorize["provider"] == "GitHubOAuth"
        assert handed["state"] == _CONSOLE_STATE
        assert exchanged.status_code == 200

    @pytest.mark.parametrize(
        ("error", "code"), [("access_denied", "cancelled"), ("server_error", "refused")]
    )
    async def test_a_sign_in_workos_sends_back_with_an_error_says_so(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
        error: str,
        code: str,
    ) -> None:
        """The security log keeps the reason it has always given these."""
        caplog.set_level(logging.INFO, logger=SECURITY_LOGGER_NAME)
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client)
            response = await client.get(
                "/gateway/auth/oidc/callback",
                params={"error": error, "state": authorize["state"]},
            )
        assert _sign_in_error(response) == code
        [failed] = [
            structured_fields(record)
            for record in caplog.records
            if record.name == SECURITY_LOGGER_NAME
        ]
        assert failed["security_details"]["reason"] == "provider_refused"

    async def test_a_state_this_browser_did_not_keep_restarts_once_then_gives_up(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos = _WorkOS()
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            restarted = await client.get(
                "/gateway/auth/oidc/callback",
                params={"code": "c", "state": "forgotten"},
            )
            assert restarted.status_code == 303
            assert restarted.headers["location"] == "/gateway/auth/oidc/login?restart=1"
            again = await _start(client, "?restart=1")
            client.cookies.clear()
            gave_up = await _come_back(client, again)
        assert _sign_in_error(gave_up) == "expired"
        assert workos.exchanged == []

    async def test_a_session_live_under_another_account_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            other = User(
                name="Eve", email=f"eve-{uuid.uuid4().hex}@example.test", role="user"
            )
            session.add(other)
            await session.commit()
            await IdentitySessionStore().record(
                session,
                user_id=other.id,
                provider="workos",
                provider_user_id="user_OTHER",
                session_id="session_ONE",
                encrypted_refresh_token="sealed-refresh-token",
                now=datetime.now(UTC),
            )
            await session.commit()
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert _sign_in_error(response) == "refused"


class TestUnderTheWorkOSDirectory:
    async def test_an_account_with_the_same_address_is_not_joined(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            session.add(User(name="Ada", email="ada@example.test", role="user"))
            await session.commit()
        config = _config(
            organization_directory="workos", gateway_signup_mode="invite_only"
        )
        app = _app(session_factory, _WorkOS(), config)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert _sign_in_error(response) == "account_conflict"

    async def test_a_refused_sign_in_still_says_where_it_was_going(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Signing in again from a page of the dashboard comes back to the
        sign-in page with that page, so it can go back there."""
        async with session_factory() as session:
            session.add(User(name="Ada", email="ada@example.test", role="user"))
            await session.commit()
        config = _config(
            organization_directory="workos", gateway_signup_mode="invite_only"
        )
        app = _app(session_factory, _WorkOS(), config)
        async with _client(app) as client:
            response = await _come_back(
                client, await _start(client, "?next=%2Fsettings%2Forg%2Fgeneral")
            )
        location = urlsplit(response.headers["location"])
        assert location.path == "/login"
        assert parse_qs(location.query) == {
            "sign_in_error": ["account_conflict"],
            "next": ["/settings/org/general"],
        }

    async def test_a_legacy_identity_is_not_moved_by_its_subject(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A row from before issuers were tracked is copied by the linking
        command, never matched and moved by an AuthKit sign-in."""
        async with session_factory() as session:
            ada = User(name="Ada", email="ada-legacy@example.test", role="user")
            session.add(ada)
            await session.flush()
            session.add(OidcIdentity(user_id=ada.id, iss=None, sub="user_ADA"))
            await session.commit()
        config = _config(
            organization_directory="workos", gateway_signup_mode="invite_only"
        )
        app = _app(session_factory, _WorkOS(), config)
        async with _client(app) as client:
            await _come_back(client, await _start(client))
        async with session_factory() as session:
            legacy = await session.scalar(
                select(OidcIdentity).where(OidcIdentity.user_id == ada.id)
            )
        assert legacy is not None and legacy.iss is None


class _Directory:
    """A directory kept outside Switch: answers `memberships`, or raises."""

    def __init__(self, memberships: object) -> None:
        self.memberships = memberships
        self.asked: list[str] = []

    async def memberships_at_sign_in(self, subject: str):
        self.asked.append(subject)
        if isinstance(self.memberships, Exception):
            raise self.memberships
        return self.memberships

    async def linkable_organization(
        self, workos_organization_id: str
    ) -> DirectoryOrganization | None:
        return None

    async def created_by(self, workos_organization_id: str) -> str | None:
        return None


class TestBringingInOrganizations:
    """Under the WorkOS directory the person's organizations are brought into
    Switch at sign-in, and neither WorkOS nor Switch failing stops it."""

    def _config(self) -> SwitchConfig:
        return _config(
            organization_directory="workos", gateway_signup_mode="invite_only"
        )

    async def test_their_organizations_are_brought_in(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        linked = f"org_workos_{uuid.uuid4().hex[:8]}"
        organization_id = f"org-{uuid.uuid4().hex[:8]}"
        async with session_factory() as session:
            session.add(
                Organization(
                    id=organization_id,
                    slug=organization_id,
                    name="Acme",
                    workos_organization_id=linked,
                )
            )
            await session.commit()
        directory = _Directory([DirectoryMembership(linked, "org_admin")])
        app = _app(session_factory, _WorkOS(), self._config(), directory)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)
        assert directory.asked == ["user_ADA"]
        async with session_factory() as session:
            member = await session.get(OrganizationMember, (organization_id, user.id))
        assert member is not None and member.role == "org_admin"

    async def test_an_unreachable_directory_does_not_stop_the_sign_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        directory = _Directory(DirectoryUnavailable("WorkOS answered 500."))
        app = _app(session_factory, _WorkOS(), self._config(), directory)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert "switch_auth" in response.cookies
        assert "WorkOS answered 500." in caplog.text

    async def test_a_failure_writing_switchs_rows_does_not_stop_the_sign_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def failing(*_args: object) -> None:
            raise OperationalError("UPDATE organization_members", {}, Exception())

        monkeypatch.setattr(oidc_routes, "bring_in_memberships", failing)
        app = _app(session_factory, _WorkOS(), self._config(), _Directory([]))
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert "switch_auth" in response.cookies
        [record] = [r for r in caplog.records if "may be behind" in r.message]
        assert record.levelname == "ERROR"

    async def _linked(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        workspace: bool,
    ) -> tuple[str, str, str | None]:
        linked = f"org_workos_{uuid.uuid4().hex[:8]}"
        organization_id = f"org-{uuid.uuid4().hex[:8]}"
        tenant_id = str(uuid.uuid4()) if workspace else None
        async with session_factory() as session:
            session.add(
                Organization(
                    id=organization_id,
                    slug=organization_id,
                    name="Acme",
                    workos_organization_id=linked,
                )
            )
            await session.flush()
            if tenant_id is not None:
                session.add(
                    Tenant(
                        id=tenant_id,
                        name="Acme",
                        slug=tenant_id,
                        organization_id=organization_id,
                    )
                )
            await session.commit()
        return linked, organization_id, tenant_id

    async def test_a_viewer_lands_in_the_default_workspace_it_makes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The first member to sign in, whatever their role, has somewhere
        to go, and is not its admin."""
        linked, organization_id, _ = await self._linked(
            session_factory, workspace=False
        )
        directory = _Directory([DirectoryMembership(linked, "member")])
        app = _app(session_factory, _WorkOS(), self._config(), directory)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)

        async with session_factory() as session:
            [workspace] = await session.scalars(
                select(Tenant).where(Tenant.organization_id == organization_id)
            )
            membership = await session.get(TenantMember, (workspace.id, user.id))
        assert workspace.name == "Default"
        assert membership is not None and membership.role == "member"
        claims = decode_jwt(response.cookies["switch_auth"], _config().keyring)
        assert claims["tenant_id"] == workspace.id

    async def test_lands_in_the_organization_the_sign_in_was_for(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Invited to a second organization, or picking it on AuthKit's page,
        the person lands in its workspace, not in the one they were in last
        nor on the workspace picker, which would ask them to choose again."""
        first, _, first_tenant = await self._linked(session_factory, workspace=True)
        second, _, second_tenant = await self._linked(session_factory, workspace=True)
        directory = _Directory(
            [
                DirectoryMembership(first, "member"),
                DirectoryMembership(second, "member"),
            ]
        )
        workos = _WorkOS()
        app = _app(session_factory, workos, self._config(), directory)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)
        async with session_factory() as session:
            row = await session.get(User, user.id)
            assert row is not None
            assert first_tenant is not None
            await UserStore().record_last_tenant(session, row, first_tenant)
            await session.commit()

        workos.organization_id = second
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        claims = decode_jwt(response.cookies["switch_auth"], _config().keyring)
        assert claims["tenant_id"] == second_tenant

        workos.organization_id = None
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        claims = decode_jwt(response.cookies["switch_auth"], _config().keyring)
        assert claims["tenant_id"] == first_tenant

    async def test_a_member_with_no_workspace_row_gets_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        linked, organization_id, tenant_id = await self._linked(
            session_factory, workspace=True
        )
        directory = _Directory([DirectoryMembership(linked, "org_admin")])
        app = _app(session_factory, _WorkOS(), self._config(), directory)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)

        async with session_factory() as session:
            workspaces = list(
                await session.scalars(
                    select(Tenant.id).where(Tenant.organization_id == organization_id)
                )
            )
            assert tenant_id is not None
            membership = await session.get(TenantMember, (tenant_id, user.id))
        assert workspaces == [tenant_id]
        assert membership is not None and membership.role == "member"

    async def test_a_failure_making_the_workspace_does_not_stop_the_sign_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        linked, organization_id, _ = await self._linked(
            session_factory, workspace=False
        )
        directory = _Directory([DirectoryMembership(linked, "member")])
        app = _app(
            session_factory, _WorkOS(), self._config(), directory, _FailingLifecycle()
        )
        registry = MetricsRegistry()
        install(registry)
        try:
            async with _client(app) as client:
                response = await _come_back(client, await _start(client))
            counted = [
                (dict(number.attributes), number.value)
                for payload in registry.collect()
                if payload.name == "switch.workos.workspace_setup_failed"
                for number in payload.numbers
            ]
        finally:
            uninstall()

        user, _ = await _signed_in_as(session_factory, response)
        assert counted == [({"stage": "sign_in"}, 1)]
        [record] = [r for r in caplog.records if "Workspace setup failed" in r.message]
        assert record.levelname == "ERROR"
        async with session_factory() as session:
            member = await session.get(OrganizationMember, (organization_id, user.id))
        assert member is not None

    async def test_an_organization_the_directory_no_longer_lists_is_left_alone(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Switch still has them in it; taking that away is the mirror's."""
        _, organization_id, _ = await self._linked(session_factory, workspace=False)
        app = _app(session_factory, _WorkOS(), self._config(), _Directory([]))
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)
        async with session_factory() as session:
            session.add(
                OrganizationMember(
                    organization_id=organization_id, user_id=user.id, role="member"
                )
            )
            await session.commit()

        async with _client(app) as client:
            await _come_back(client, await _start(client))

        async with session_factory() as session:
            workspaces = list(
                await session.scalars(
                    select(Tenant).where(Tenant.organization_id == organization_id)
                )
            )
        assert workspaces == []


class _LinkingDirectory(_Directory):
    """A directory that answers `linkable_organization` from `linkable`, and
    raises any exception found there."""

    def __init__(
        self,
        memberships: list[DirectoryMembership],
        linkable: dict[str, DirectoryOrganization | Exception | None],
    ) -> None:
        super().__init__(memberships)
        self.linkable = linkable

    async def linkable_organization(
        self, workos_organization_id: str
    ) -> DirectoryOrganization | None:
        answer = self.linkable[workos_organization_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _customer() -> str:
    return f"ten_{uuid.uuid4()}"


class TestLinkingAtSignIn:
    """A WorkOS organization no Switch organization follows is made and
    linked at the first sign-in of any of its members."""

    def _config(self) -> SwitchConfig:
        return _config(
            organization_directory="workos", gateway_signup_mode="invite_only"
        )

    async def test_a_member_lands_in_the_default_of_the_organization_it_links(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        customer = _customer()
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, customer, "Acme Rockets")},
        )
        app = _app(session_factory, _WorkOS(), self._config(), directory)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        user, _ = await _signed_in_as(session_factory, response)

        async with session_factory() as session:
            [organization] = await session.scalars(
                select(Organization).where(
                    Organization.workos_organization_id == workos_id
                )
            )
            member = await session.get(OrganizationMember, (organization.id, user.id))
            [workspace] = await session.scalars(
                select(Tenant).where(Tenant.organization_id == organization.id)
            )
            [linked] = await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == organization.id,
                    OrganizationAuditEvent.action
                    == OrganizationAuditAction.LINKED_TO_DIRECTORY,
                )
            )
            counted = await session.scalar(
                select(User.organizations_created).where(User.id == user.id)
            )
        assert (organization.name, organization.customer_id) == (
            "Acme Rockets",
            customer,
        )
        assert member is not None and member.role == "member"
        assert workspace.name == "Default"
        claims = decode_jwt(response.cookies["switch_auth"], _config().keyring)
        assert claims["tenant_id"] == workspace.id
        assert linked.actor_user_id is None
        assert linked.details == {
            "workos_organization_id": workos_id,
            "customer_id": customer,
            "source": "sign_in",
        }
        assert counted == 0

    async def _sign_in(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        directory: object,
        config: SwitchConfig | None = None,
    ) -> tuple[httpx.Response, list[float]]:
        """Sign in, and return the response and what `link_failed` counted."""
        app = _app(session_factory, _WorkOS(), config or self._config(), directory)
        registry = MetricsRegistry()
        install(registry)
        try:
            async with _client(app) as client:
                response = await _come_back(client, await _start(client))
            counted = [
                number.value
                for payload in registry.collect()
                if payload.name == "switch.workos.link_failed"
                for number in payload.numbers
            ]
        finally:
            uninstall()
        assert "switch_auth" in response.cookies
        return response, counted

    async def _organizations(
        self, session_factory: async_sessionmaker[AsyncSession], workos_id: str
    ) -> list[Organization]:
        async with session_factory() as session:
            return list(
                await session.scalars(
                    select(Organization).where(
                        Organization.workos_organization_id == workos_id
                    )
                )
            )

    async def test_an_organization_that_is_not_applicable_is_not_linked_or_counted(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")], {workos_id: None}
        )
        _, counted = await self._sign_in(session_factory, directory)
        assert await self._organizations(session_factory, workos_id) == []
        assert counted == []
        [record] = [r for r in caplog.records if "not applicable" in r.message]
        assert record.levelname == "WARNING"

    async def test_workos_failing_on_the_read_is_counted_and_the_sign_in_goes_ahead(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryUnavailable("WorkOS answered 500.")},
        )
        _, counted = await self._sign_in(session_factory, directory)
        assert await self._organizations(session_factory, workos_id) == []
        assert counted == [1]

    async def test_a_database_failure_on_the_insert_is_counted_and_the_sign_in_goes_ahead(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def failing(*_args: object) -> None:
            raise OperationalError("INSERT INTO organizations", {}, Exception())

        monkeypatch.setattr(OrganizationStore, "create", failing)
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, _customer(), "Acme")},
        )
        _, counted = await self._sign_in(session_factory, directory)
        assert await self._organizations(session_factory, workos_id) == []
        assert counted == [1]

    async def test_every_slug_taken_is_counted_and_the_sign_in_goes_ahead(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def taken(_self: object, _session: object, organization: Organization):
            raise OrganizationSlugTaken(organization.slug)

        monkeypatch.setattr(OrganizationStore, "create", taken)
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, _customer(), "Acme")},
        )
        _, counted = await self._sign_in(session_factory, directory)
        assert await self._organizations(session_factory, workos_id) == []
        assert counted == [1]

    async def test_a_customer_id_is_stored_in_lowercase(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        customer = _customer()
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, customer.upper(), "Acme")},
        )
        await self._sign_in(session_factory, directory)
        [organization] = await self._organizations(session_factory, workos_id)
        assert organization.customer_id == customer

    async def test_an_organization_linked_meanwhile_is_joined_not_made_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Another sign-in or a create links it after this sign-in finds it
        unfollowed. The person joins that organization and its one Default."""
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        customer = _customer()

        class _LinkedMeanwhile(_LinkingDirectory):
            async def linkable_organization(
                self, workos_organization_id: str
            ) -> DirectoryOrganization | None:
                async with session_factory() as session:
                    session.add(
                        Organization(
                            id=f"org-{uuid.uuid4().hex[:8]}",
                            slug="acme-first",
                            name="Acme",
                            workos_organization_id=workos_id,
                            customer_id=customer,
                        )
                    )
                    await session.commit()
                return await super().linkable_organization(workos_organization_id)

        directory = _LinkedMeanwhile(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, customer, "Acme")},
        )
        response, counted = await self._sign_in(session_factory, directory)
        user, _ = await _signed_in_as(session_factory, response)

        [organization] = await self._organizations(session_factory, workos_id)
        async with session_factory() as session:
            member = await session.get(OrganizationMember, (organization.id, user.id))
            [workspace] = await session.scalars(
                select(Tenant).where(Tenant.organization_id == organization.id)
            )
        assert organization.slug == "acme-first"
        assert member is not None and member.role == "member"
        assert workspace.name == "Default"
        assert counted == []

    async def test_a_customer_another_organization_holds_changes_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        other_workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        customer = _customer()
        async with session_factory() as session:
            session.add(
                Organization(
                    id=f"org-{uuid.uuid4().hex[:8]}",
                    slug="acme-other",
                    name="Acme",
                    workos_organization_id=other_workos_id,
                    customer_id=customer,
                )
            )
            await session.commit()
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, customer, "Acme")},
        )
        _, counted = await self._sign_in(session_factory, directory)
        assert await self._organizations(session_factory, workos_id) == []
        assert counted == []
        [record] = [r for r in caplog.records if "holds its customer" in r.message]
        assert record.levelname == "WARNING"
        assert workos_id in record.getMessage() and customer in record.getMessage()

    async def test_a_taken_slug_gets_a_suffix(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            session.add(
                Organization(id=f"org-{uuid.uuid4().hex[:8]}", slug="acme", name="Acme")
            )
            await session.commit()
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, _customer(), "Acme")},
        )
        await self._sign_in(session_factory, directory)
        [organization] = await self._organizations(session_factory, workos_id)
        assert organization.slug.startswith("acme-")
        assert organization.name == "Acme"

    async def test_a_name_with_no_letter_or_digit_gets_the_generic_slug(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        workos_id = f"org_workos_{uuid.uuid4().hex[:8]}"
        directory = _LinkingDirectory(
            [DirectoryMembership(workos_id, "member")],
            {workos_id: DirectoryOrganization(workos_id, _customer(), "株式会社")},
        )
        await self._sign_in(session_factory, directory)
        [organization] = await self._organizations(session_factory, workos_id)
        assert (organization.slug, organization.name) == ("organization", "株式会社")

    async def test_the_local_directory_links_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        response, counted = await self._sign_in(
            session_factory,
            LocalDirectory(),
            _config(gateway_signup_mode="invite_only"),
        )
        user, _ = await _signed_in_as(session_factory, response)
        async with session_factory() as session:
            organizations = list(
                await session.scalars(
                    select(Organization.id).where(Organization.id != TENANT_ZERO_ID)
                )
            )
            memberships = list(
                await session.scalars(
                    select(OrganizationMember).where(
                        OrganizationMember.user_id == user.id
                    )
                )
            )
        assert (organizations, memberships, counted) == ([], [], [])


_CONSOLE_VERIFIER = "v" * 43
_CONSOLE_STATE = "s" * 24
_CONSOLE_RETURN_TO = "http://127.0.0.1:51234/switch-sign-in"
_CONSOLE_HANDOFF = {
    "return_to": _CONSOLE_RETURN_TO,
    "state": _CONSOLE_STATE,
    "challenge": base64.urlsafe_b64encode(
        hashlib.sha256(_CONSOLE_VERIFIER.encode()).digest()
    )
    .rstrip(b"=")
    .decode(),
}
_FROM_CONSOLE = "?" + urlencode(_CONSOLE_HANDOFF)


def _back_at_console(response: httpx.Response) -> dict[str, str]:
    """What a sign-in brought back to the Console listening on this computer."""
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        _CONSOLE_RETURN_TO
    )
    return {key: values[0] for key, values in parse_qs(location.query).items()}


def _restarted(response: httpx.Response) -> str:
    """Where a sign-in AuthKit sent back unknown starts again, as a query."""
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers["location"])
    assert location.path == "/gateway/auth/oidc/login"
    return location.query


class _CreatorsDirectory(_Directory):
    """A directory that answers `created_by` from `creators`, raises any
    exception found there, and records each organization asked about."""

    def __init__(
        self,
        memberships: list[DirectoryMembership],
        creators: dict[str, str | Exception | None],
    ) -> None:
        super().__init__(memberships)
        self.creators = creators
        self.read: list[str] = []

    async def created_by(self, workos_organization_id: str) -> str | None:
        self.read.append(workos_organization_id)
        answer = self.creators[workos_organization_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


class TestTheCreatorAtSignIn:
    """Sign-in records the WorkOS organization the person created, so the
    session stops offering to create one to someone in a workspace."""

    async def _sign_in(
        self, session_factory: async_sessionmaker[AsyncSession], directory: object
    ) -> User:
        config = _config(organization_directory="workos", gateway_signup_mode="open")
        app = _app(session_factory, _WorkOS(), config, directory)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client))
        assert "switch_auth" in response.cookies
        user, _ = await _signed_in_as(session_factory, response)
        return user

    async def test_an_org_admin_who_created_their_organization_is_recorded(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        directory = _CreatorsDirectory(
            [
                DirectoryMembership("org_SOMEONE_ELSES", "org_admin"),
                DirectoryMembership("org_THEIRS", "org_admin"),
                DirectoryMembership("org_ANOTHER", "org_admin"),
            ],
            {
                "org_SOMEONE_ELSES": "user_SOMEONE_ELSE",
                "org_THEIRS": "user_ADA",
                "org_ANOTHER": "user_SOMEONE_ELSE",
            },
        )

        user = await self._sign_in(session_factory, directory)

        assert user.created_directory_organization_id == "org_THEIRS"
        # It stops at the first that names them.
        assert directory.read == ["org_SOMEONE_ELSES", "org_THEIRS"]

    async def test_a_member_causes_no_read(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        directory = _CreatorsDirectory(
            [DirectoryMembership("org_THEIRS", "member")], {"org_THEIRS": "user_ADA"}
        )

        user = await self._sign_in(session_factory, directory)

        assert directory.read == []
        assert user.created_directory_organization_id is None

    async def test_an_organization_someone_else_created_records_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        directory = _CreatorsDirectory(
            [DirectoryMembership("org_SOMEONE_ELSES", "org_admin")],
            {"org_SOMEONE_ELSES": "user_SOMEONE_ELSE"},
        )

        user = await self._sign_in(session_factory, directory)

        assert user.created_directory_organization_id is None

    async def test_an_organization_workos_cannot_read_is_skipped(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        directory = _CreatorsDirectory(
            [
                DirectoryMembership("org_UNREADABLE", "org_admin"),
                DirectoryMembership("org_THEIRS", "org_admin"),
            ],
            {
                "org_UNREADABLE": DirectoryUnavailable("WorkOS answered 404."),
                "org_THEIRS": "user_ADA",
            },
        )

        user = await self._sign_in(session_factory, directory)

        assert user.created_directory_organization_id == "org_THEIRS"
        assert directory.read == ["org_UNREADABLE", "org_THEIRS"]
        [record] = [r for r in caplog.records if "WorkOS answered 404." in r.message]
        assert record.levelname == "WARNING"

    async def test_workos_failing_does_not_stop_the_sign_in(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        directory = _CreatorsDirectory(
            [DirectoryMembership("org_THEIRS", "org_admin")],
            {"org_THEIRS": DirectoryUnavailable("WorkOS answered 500.")},
        )

        user = await self._sign_in(session_factory, directory)

        assert user.created_directory_organization_id is None

    async def test_someone_already_recorded_causes_no_read(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        memberships = [DirectoryMembership("org_THEIRS", "org_admin")]
        await self._sign_in(
            session_factory, _CreatorsDirectory(memberships, {"org_THEIRS": "user_ADA"})
        )
        again = _CreatorsDirectory(memberships, {"org_THEIRS": "user_ADA"})

        user = await self._sign_in(session_factory, again)

        assert again.read == []
        assert user.created_directory_organization_id == "org_THEIRS"


_APP_URL = "https://designs.example.test/"
_APP_PAGE = "https://designs.example.test/design/r1"


class TestHandingTheSignInBackToAnApp:
    """An app installed in a workspace, served on its own address, signs in
    the way Switch Console does: the code comes back to its page, and the
    page trades it through its own forwarder for a cookie on its address."""

    async def test_the_code_comes_back_to_the_apps_page_and_trades_for_a_cookie(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _installed(monkeypatch, _APP_URL)
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(
                client, "?" + urlencode({**_CONSOLE_HANDOFF, "return_to": _APP_PAGE})
            )
            back = await _come_back(client, authorize)
            assert "switch_auth" not in back.cookies
            assert back.status_code == 303, back.text
            location = urlsplit(back.headers["location"])
            assert f"{location.scheme}://{location.netloc}{location.path}" == _APP_PAGE
            handed = {k: v[0] for k, v in parse_qs(location.query).items()}
            assert handed["state"] == _CONSOLE_STATE
            exchanged = await client.post(
                "/gateway/auth/oidc/exchange",
                json={"code": handed["code"], "verifier": _CONSOLE_VERIFIER},
                headers={"Origin": "https://designs.example.test"},
            )
        assert exchanged.status_code == 200, exchanged.text
        assert "switch_auth" in exchanged.cookies
        _, row = await _signed_in_as(session_factory, exchanged)
        assert row.session_id == "session_ONE"

    async def test_a_sign_in_that_fails_tells_the_app_why(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _installed(monkeypatch, _APP_URL)
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(
                client, "?" + urlencode({**_CONSOLE_HANDOFF, "return_to": _APP_PAGE})
            )
            response = await client.get(
                "/gateway/auth/oidc/callback",
                params={"error": "access_denied", "state": authorize["state"]},
            )
        location = urlsplit(response.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == _APP_PAGE
        assert parse_qs(location.query)["error"] == ["cancelled"]


class TestHandingTheSignInBackToConsole:
    async def test_the_code_carries_the_session_into_consoles_cookie(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, _FROM_CONSOLE)
            back = await _come_back(client, authorize)
            assert "switch_auth" not in back.cookies
            handed = _back_at_console(back)
            assert handed["state"] == _CONSOLE_STATE
            exchanged = await client.post(
                "/gateway/auth/oidc/exchange",
                json={"code": handed["code"], "verifier": _CONSOLE_VERIFIER},
            )
        assert exchanged.status_code == 200
        _, row = await _signed_in_as(session_factory, exchanged)
        assert row.session_id == "session_ONE"

    @pytest.mark.parametrize(
        ("error", "code"), [("access_denied", "cancelled"), ("server_error", "refused")]
    )
    async def test_one_workos_sends_back_with_an_error_tells_console_why(
        self, session_factory: async_sessionmaker[AsyncSession], error: str, code: str
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, _FROM_CONSOLE)
            response = await client.get(
                "/gateway/auth/oidc/callback",
                params={"error": error, "state": authorize["state"]},
            )
        assert _back_at_console(response) == {"error": code, "state": _CONSOLE_STATE}
        assert "switch_auth" not in response.cookies

    async def test_one_refused_after_workos_tells_console_why(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            session.add(User(name="Ada", email="ada@example.test", role="user"))
            await session.commit()
        config = _config(
            organization_directory="workos", gateway_signup_mode="invite_only"
        )
        app = _app(session_factory, _WorkOS(), config)
        async with _client(app) as client:
            response = await _come_back(client, await _start(client, _FROM_CONSOLE))
        assert _back_at_console(response) == {
            "error": "account_conflict",
            "state": _CONSOLE_STATE,
        }

    async def test_one_whose_cookie_is_gone_starts_again_still_handed_back(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A new account's sign-up outlasts the login cookie: the state alone
        still says the sign-in is Console's."""
        workos = _WorkOS()
        app = _app(session_factory, workos, _config())
        async with _client(app) as client:
            authorize = await _start(client, _FROM_CONSOLE)
            client.cookies.clear()
            query = _restarted(await _come_back(client, authorize))
            assert parse_qs(query) == {
                "restart": ["1"],
                **{key: [value] for key, value in _CONSOLE_HANDOFF.items()},
            }
            again = await _start(client, f"?{query}")
            handed = _back_at_console(await _come_back(client, again))
            exchanged = await client.post(
                "/gateway/auth/oidc/exchange",
                json={"code": handed["code"], "verifier": _CONSOLE_VERIFIER},
            )
        assert exchanged.status_code == 200
        assert len(workos.exchanged) == 1

    async def test_one_pushed_out_by_newer_sign_ins_starts_again_still_handed_back(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, _FROM_CONSOLE)
            for _ in range(authkit_sign_in._PENDING_LIMIT):
                await _start(client)
            query = _restarted(await _come_back(client, authorize))
        assert parse_qs(query)["return_to"] == [_CONSOLE_RETURN_TO]

    async def test_one_kept_too_long_starts_again_still_handed_back(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, _FROM_CONSOLE)
            later = time.time() + authkit_sign_in._PENDING_TTL_SECONDS + 60
            monkeypatch.setattr(authkit_sign_in.time, "time", lambda: later)
            query = _restarted(await _come_back(client, authorize))
        assert parse_qs(query)["state"] == [_CONSOLE_STATE]

    async def test_one_that_comes_back_unknown_twice_tells_console_it_expired(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, _FROM_CONSOLE)
            client.cookies.clear()
            query = _restarted(await _come_back(client, authorize))
            again = await _start(client, f"?{query}")
            client.cookies.clear()
            response = await _come_back(client, again)
        assert _back_at_console(response) == {
            "error": "expired",
            "state": _CONSOLE_STATE,
        }

    async def test_a_hand_back_older_than_console_waits_is_not_honoured(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            authorize = await _start(client, _FROM_CONSOLE)
            client.cookies.clear()
            later = time.time() + authkit_sign_in._SEALED_TTL_SECONDS + 60
            monkeypatch.setattr(authkit_sign_in.time, "time", lambda: later)
            response = await _come_back(client, authorize)
        assert response.headers["location"] == "/gateway/auth/oidc/login?restart=1"

    async def test_a_state_sealed_by_another_key_is_not_handed_back(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        other = _config(secret_keys="other:" + "y" * 40).keyring.encrypt(
            json.dumps({"handoff": _CONSOLE_HANDOFF, "at": int(time.time())})
        )
        app = _app(session_factory, _WorkOS(), _config())
        async with _client(app) as client:
            response = await client.get(
                "/gateway/auth/oidc/callback",
                params={"code": "c", "state": f"h.{other}"},
            )
        assert response.headers["location"] == "/gateway/auth/oidc/login?restart=1"
        assert "cannot open" in caplog.text

    @pytest.mark.parametrize(
        "payload",
        [
            {"handoff": _CONSOLE_HANDOFF},
            {"handoff": _CONSOLE_HANDOFF, "at": "soon"},
            {"handoff": ["not", "a", "hand-back"], "at": int(time.time())},
            ["not", "an", "object"],
        ],
    )
    async def test_a_sealed_state_of_the_wrong_shape_restarts_rather_than_failing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
        payload: object,
    ) -> None:
        config = _config()
        sealed = config.keyring.encrypt(json.dumps(payload))
        app = _app(session_factory, _WorkOS(), config)
        async with _client(app) as client:
            response = await client.get(
                "/gateway/auth/oidc/callback",
                params={"code": "c", "state": f"h.{sealed}"},
            )
        assert response.headers["location"] == "/gateway/auth/oidc/login?restart=1"
        assert "wrong shape" in caplog.text


class TestTheAddressASignInCameFrom:
    """The client's own address, as uvicorn resolved it behind the proxies it
    trusts (`FORWARDED_ALLOW_IPS`), never a proxy's."""

    def _request(self, client: str) -> SimpleNamespace:
        return SimpleNamespace(client=SimpleNamespace(host=client), headers={})

    def test_a_clients_own_address_is_sent(self) -> None:
        request = self._request("198.51.100.7")
        assert authkit_sign_in.client_ip(request) == "198.51.100.7"  # type: ignore[arg-type]

    def test_an_ipv4_address_carried_in_ipv6_is_sent_as_ipv4(self) -> None:
        request = self._request("::ffff:198.51.100.7")
        assert authkit_sign_in.client_ip(request) == "198.51.100.7"  # type: ignore[arg-type]

    @pytest.mark.parametrize("proxy", ["10.0.0.5", "127.0.0.1", "fd00::1", ""])
    def test_a_proxys_address_or_none_is_not_sent(self, proxy: str) -> None:
        assert authkit_sign_in.client_ip(self._request(proxy)) is None  # type: ignore[arg-type]

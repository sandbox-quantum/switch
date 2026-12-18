import asyncio
import html
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from switch_core.connections.adapters import github as github_adapter
from switch_core.connections.adapters.github import GitHubAdapter, GitHubApp
from switch_core.connections.broker import SWITCHED_OFF, ServiceBroker
from switch_core.connections.loader import CATALOG
from switch_core.connections.organization_apps import OrganizationApp
from switch_core.connections.sign_in_flows import SignInFlows
from switch_core.db.models import (
    TENANT_ZERO_ID,
    ServiceConnection,
    ServiceTokenIssuance,
    SignInFlow,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.user_store import UserStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.gateway.auth import create_jwt, get_current_user
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
    get_user_store,
)
from switch_core.gateway.github_connections import APP_CHANGED, router
from switch_core.keys import Keyring
from switch_core.providers.github import (
    GitHubConnections,
    GitHubError,
    GitHubReach,
    TokenOwner,
)
from switch_core.providers.github_installation import GitHubInstallationCredentials
from switch_core.tenant_context import tenant_scope

TEST_KEYRING = Keyring.parse("test:" + "x" * 40, legacy_secret=None)


@pytest.fixture
async def github_app(request, tmp_path, session_factory):
    """The GitHub routes on their own. Parametrize indirectly with True for the
    workspace switch to apply, as the `service_connections` flag makes it."""
    workspace_gate = getattr(request, "param", False)
    config = tmp_path / "github.json"
    config.write_text(
        json.dumps(
            {
                "client_id": "example-client",
                "client_secret": "SYNTHETIC-PLACEHOLDER",
                "slug": "example-app",
                "origin": "https://switch.example.com",
            }
        )
    )
    github = GitHubConnections.from_file(str(config))
    github.exchange = AsyncMock(
        return_value={
            "access_token": "SYNTHETIC-ACCESS",
            "refresh_token": "SYNTHETIC-REFRESH",
            "expires_at": time.time() + 3600,
            "refresh_expires_at": time.time() + 7200,
        }
    )
    github.revoke = AsyncMock()
    github.request = AsyncMock(return_value={"id": 123, "login": "example-user"})
    github.repositories = AsyncMock(
        return_value=GitHubReach(
            installations=[
                {
                    "id": 456,
                    "account": "example-user",
                    "repositories": [
                        {
                            "id": 789,
                            "name": "example/project",
                            "permissions": {"push": True},
                        }
                    ],
                }
            ],
            sso_hidden=[],
        )
    )
    async with session_factory() as session:
        user = User(
            id="github-user",
            name="User",
            email="github@example.com",
            role="user",
            password_hash="unused",
        )
        session.add(user)
        await session.commit()
    identity = {"user": user}

    app = _process(github, identity, session_factory, workspace_gate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://switch.example.com"
    ) as client:
        yield client, github, identity, session_factory


def _process(
    github, identity, session_factory, workspace_gate: bool, organization_apps=None
) -> FastAPI:
    """One switch-core process's gateway: its own app, broker and flow store,
    on the shared database."""

    async def sessions():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.state.github_connections = github
    app.state.sign_in_flows = SignInFlows(session_factory, TEST_KEYRING)
    app.state.service_broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters={}
        if github is None
        else {
            "github": GitHubAdapter(
                CATALOG["github"].definition, github, AsyncMock(), read_only=False
            )
        },
        organization_apps=organization_apps,
        disabled={},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=workspace_gate,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    app.include_router(router, prefix="/gateway")
    app.dependency_overrides[get_current_user] = lambda: identity["user"]
    app.dependency_overrides[get_session] = sessions
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_user_store] = UserStore
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(keyring=TEST_KEYRING)
    return app


def _rebroker(
    client,
    session_factory,
    *,
    adapters: dict,
    disabled: dict[str, str],
    public_url: str | None,
) -> None:
    """Give the process another broker, as a restart with other settings
    would: other `DISABLED_SERVICES`, another public URL, or no App."""
    client._transport.app.state.service_broker = ServiceBroker(
        session_factory=session_factory,
        keyring=TEST_KEYRING,
        catalog=CATALOG,
        adapters=adapters,
        organization_apps=None,
        disabled=disabled,
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=public_url,
        allow_non_expiring_keys=False,
    )


class _EachRequestToTheNextProcess(httpx.AsyncBaseTransport):
    """A load balancer with no stickiness: each request goes to the next of
    the processes, in turn."""

    def __init__(self, *apps: FastAPI) -> None:
        self._transports = [httpx.ASGITransport(app=app) for app in apps]
        self._next = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._transports[self._next % len(self._transports)]
        self._next += 1
        return await transport.handle_async_request(request)


BASE = "/gateway/provider-connections/github"
SECRET = "b" * 43


async def authorize(client):
    state = secrets.token_urlsafe(32)
    response = await client.post(
        BASE + "/flows",
        json={"port": 12345, "state": state, "completion_secret": SECRET},
    )
    assert response.status_code == 200
    started = response.json()
    response = await client.get(started["url"])
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["state"] == [state]
    assert query["code_challenge_method"] == ["S256"]
    assert "HttpOnly" in response.headers["set-cookie"]
    return state


async def relay(client, flow_id):
    """The browser comes back from GitHub and is sent on to Console's listener."""
    response = await client.get(
        BASE + "/callback", params={"state": flow_id, "code": "SYNTHETIC-CODE"}
    )
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert (location.hostname, location.port, location.path) == (
        "127.0.0.1",
        12345,
        "/switch-github/callback",
    )
    assert parse_qs(location.query)["state"] == [flow_id]


async def complete(client, flow_id):
    return await client.post(
        BASE + f"/flows/{flow_id}/complete",
        json={"code": "SYNTHETIC-CODE", "completion_secret": SECRET},
    )


async def test_browser_handoff_completes_through_console_and_saves_encrypted(
    github_app,
):
    client, github, _, factory = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    github.exchange.assert_not_called()
    assert (await client.get(BASE + f"/flows/{flow_id}")).json()["status"] == "pending"
    before = (await client.get(BASE)).json()
    assert (before["status"], before["can_revoke"]) == ("not_connected", False)
    completed = await complete(client, flow_id)
    assert completed.status_code == 200, completed.text
    assert completed.json() == {"warning": None, "login": "example-user"}
    # The outcome stays readable, without the token, until Console drops it.
    assert (await client.get(BASE + f"/flows/{flow_id}")).json() == {
        "status": "connected",
        "login": "example-user",
        "error": None,
        "warning": None,
    }
    status = await client.get(BASE)
    assert (
        status.json()["installations"][0]["repositories"][0]["name"]
        == "example/project"
    )
    assert status.json()["sso_hidden_organizations"] == []
    assert status.json()["can_revoke"] is True
    assert status.json()["app"] == {
        "slug": "example-app",
        "url": "https://github.com/apps/example-app",
        "source": "server",
    }
    assert "SYNTHETIC-ACCESS" not in status.text
    async with factory() as session:
        row = await session.scalar(
            select(ServiceConnection).where(ServiceConnection.service == "github")
        )
        assert "SYNTHETIC-ACCESS" not in row.encrypted_secret
        assert (
            json.loads(TEST_KEYRING.decrypt(row.encrypted_secret))["access_token"]
            == "SYNTHETIC-ACCESS"
        )
        flow = await session.scalar(select(SignInFlow).where(SignInFlow.id == flow_id))
        assert flow is not None and flow.encrypted_result is None
    assert (await client.delete(BASE + f"/flows/{flow_id}")).status_code == 204
    assert (await client.get(BASE + f"/flows/{flow_id}")).status_code == 410
    assert (await client.delete(BASE)).status_code == 200
    github.revoke.assert_awaited_once_with("SYNTHETIC-ACCESS")
    assert (await client.get(BASE)).json()["status"] == "not_connected"


async def _signed_in(factory, user) -> str:
    """The user a member of the workspace, and their Switch session cookie."""
    async with factory() as session:
        session.add(
            TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role="member")
        )
        await session.commit()
    return create_jwt(
        user.id,
        user.email,
        user.role,
        TEST_KEYRING,
        TENANT_ZERO_ID,
        session_version=0,
        auth_time=datetime.now(UTC),
        session_id=secrets.token_urlsafe(16),
        identity_session=None,
    )


async def test_connects_from_the_web_and_returns_to_the_connector_page(github_app):
    client, github, identity, factory = github_app
    client.cookies.set("switch_auth", await _signed_in(factory, identity["user"]))
    started = await client.post(BASE + "/flows/web")
    assert started.status_code == 200, started.text
    state = started.json()["id"]
    assert started.json()["url"] == (
        f"https://switch.example.com{BASE}/authorize?state={state}"
    )
    left = await client.get(started.json()["url"])
    assert left.status_code == 307, left.text
    assert parse_qs(urlsplit(left.headers["location"]).query)["state"] == [state]

    returned = await client.get(
        BASE + "/callback", params={"state": state, "code": "SYNTHETIC-CODE"}
    )
    assert returned.status_code == 303, returned.text
    assert returned.headers["location"] == f"/connectors/github?sign_in={state}"
    assert (await client.get(BASE + f"/flows/{state}")).json() == {
        "status": "connected",
        "login": "example-user",
        "error": None,
        "warning": None,
    }
    async with factory() as session:
        row = await session.scalar(
            select(ServiceConnection).where(ServiceConnection.service == "github")
        )
    assert row is not None and row.external_identity == "example-user"
    # Switch Console cannot complete it: nothing holds its secret, and the
    # code was already used here.
    assert (await complete(client, state)).status_code == 400


async def test_a_page_open_at_another_host_is_told_both_addresses(github_app):
    """GitHub returns the browser to the App's origin, where the session cookie
    is missing for a page open on another host. Naming only the origin read as
    the same address twice to someone already on a Switch address."""
    client, github, identity, factory = github_app
    client.cookies.set("switch_auth", await _signed_in(factory, identity["user"]))
    refused = await client.post(
        BASE + "/flows/web", headers={"origin": "https://switch-api.example.com"}
    )
    same_host = await client.post(
        BASE + "/flows/web", headers={"origin": "https://switch.example.com:8443"}
    )
    assert refused.status_code == 409
    assert refused.json()["detail"] == (
        "You're on https://switch-api.example.com; GitHub returns sign-ins to "
        "https://switch.example.com. Open Switch at https://switch.example.com "
        "and connect from there."
    )
    assert same_host.status_code == 200, same_host.text


async def test_a_web_sign_in_finishes_only_in_its_owners_browser(github_app):
    client, github, identity, factory = github_app
    session_cookie = await _signed_in(factory, identity["user"])
    client.cookies.set("switch_auth", session_cookie)
    started = await client.post(BASE + "/flows/web")
    state = started.json()["id"]
    left = await client.get(started.json()["url"])
    assert left.status_code == 307

    # Sent on to another browser, signed in to nothing: the link and the
    # return both refuse it, and GitHub is never asked for a token.
    client.cookies.delete("switch_auth")
    refused = await client.get(
        BASE + "/callback", params={"state": state, "code": "SYNTHETIC-CODE"}
    )
    assert refused.status_code == 403
    assert (await client.get(started.json()["url"])).status_code == 403
    github.exchange.assert_not_called()

    client.cookies.set("switch_auth", session_cookie)
    returned = await client.get(
        BASE + "/callback", params={"state": state, "code": "SYNTHETIC-CODE"}
    )
    assert returned.status_code == 303
    assert (await client.get(BASE + f"/flows/{state}")).json()["status"] == "connected"


async def _web_sign_in(client) -> tuple[str, httpx.Response]:
    """Start a sign-in from the web, leave through Core, and come back from
    GitHub with a code: the flow's id and where the browser was sent."""
    started = await client.post(BASE + "/flows/web")
    assert started.status_code == 200, started.text
    state = started.json()["id"]
    assert (await client.get(started.json()["url"])).status_code == 307
    returned = await client.get(
        BASE + "/callback", params={"state": state, "code": "SYNTHETIC-CODE"}
    )
    assert returned.headers["location"] == f"/connectors/github?sign_in={state}"
    return state, returned


async def test_a_web_sign_in_linked_elsewhere_says_why_and_is_revoked(github_app):
    client, github, identity, factory = github_app
    first = await authorize(client)
    await relay(client, first)
    assert (await complete(client, first)).status_code == 200
    async with factory() as session:
        other = User(
            id="other-github-user",
            name="Other",
            email="other@example.com",
            role="user",
            password_hash="unused",
        )
        session.add(other)
        await session.commit()
    identity["user"] = other
    github.exchange.return_value = {
        **github.exchange.return_value,
        "access_token": "SYNTHETIC-SECOND-ACCESS",
    }
    client.cookies.set("switch_auth", await _signed_in(factory, other))
    state, _ = await _web_sign_in(client)
    status = (await client.get(BASE + f"/flows/{state}")).json()
    assert status["status"] == "failed"
    assert "already linked to another Switch user" in status["error"]
    github.revoke.assert_awaited_once_with("SYNTHETIC-SECOND-ACCESS")


async def test_a_web_sign_in_that_fails_unexpectedly_still_returns_to_the_page(
    github_app, caplog
):
    client, github, identity, factory = github_app
    client.cookies.set("switch_auth", await _signed_in(factory, identity["user"]))
    github.request.side_effect = RuntimeError("synthetic failure")
    state, returned = await _web_sign_in(client)
    assert returned.status_code == 303
    status = (await client.get(BASE + f"/flows/{state}")).json()
    assert (status["status"], status["error"]) == (
        "failed",
        "Switch couldn't save your GitHub connection. Connect again.",
    )
    assert any(
        record.levelname == "ERROR" and "from the web failed" in record.message
        for record in caplog.records
    )


async def test_a_console_sign_in_that_fails_unexpectedly_fails_the_flow_and_says_why(
    github_app, caplog
):
    client, github, _, factory = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    github.request.side_effect = RuntimeError("synthetic failure")
    failed = await complete(client, flow_id)
    saved = "Switch couldn't save your GitHub connection. Connect again."
    assert (failed.status_code, failed.json()) == (500, {"detail": saved})
    status = (await client.get(BASE + f"/flows/{flow_id}")).json()
    assert (status["status"], status["error"]) == ("failed", saved)
    async with factory() as session:
        assert (
            await session.scalar(
                select(ServiceConnection).where(ServiceConnection.service == "github")
            )
            is None
        )
    assert any(
        record.levelname == "ERROR" and "from Switch Console failed" in record.message
        for record in caplog.records
    )


async def test_a_cancelled_web_sign_in_says_so_on_the_page(github_app):
    client, github, identity, factory = github_app
    client.cookies.set("switch_auth", await _signed_in(factory, identity["user"]))
    started = await client.post(BASE + "/flows/web")
    state = started.json()["id"]
    await client.get(started.json()["url"])
    returned = await client.get(
        BASE + "/callback", params={"state": state, "error": "access_denied"}
    )
    assert returned.headers["location"] == f"/connectors/github?sign_in={state}"
    status = (await client.get(BASE + f"/flows/{state}")).json()
    assert (status["status"], status["error"]) == (
        "failed",
        "GitHub sign-in was cancelled.",
    )
    github.exchange.assert_not_called()


async def test_a_page_open_at_another_address_is_told_where_to_connect_github(
    github_app,
):
    client, github, identity, factory = github_app
    client.cookies.set("switch_auth", await _signed_in(factory, identity["user"]))
    refused = await client.post(
        BASE + "/flows/web", headers={"Origin": "https://switch.internal.example"}
    )
    assert refused.status_code == 409
    assert "Open Switch at https://switch.example.com" in refused.json()["detail"]
    allowed = await client.post(
        BASE + "/flows/web", headers={"Origin": "https://switch.example.com"}
    )
    assert allowed.status_code == 200, allowed.text


async def test_a_connection_through_a_replaced_app_tells_its_owner_to_reconnect(
    github_app,
):
    client, _, _, factory = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    assert (await complete(client, flow_id)).status_code == 200
    async with factory() as session:
        await session.execute(
            update(ServiceConnection)
            .where(ServiceConnection.service == "github")
            .values(oauth_client_id="old-client")
        )
        await session.commit()

    # Once as the replaced app is found, and again once it is recorded.
    for _ in range(2):
        response = await client.get(BASE)
        assert response.status_code == 422
        assert response.json()["detail"] == (
            "GitHub was connected through an app Switch no longer uses. "
            "Reconnect GitHub in Switch Console, under Connectors."
        )


@pytest.mark.parametrize(
    ("origin", "secure"),
    [("https://switch.example.com", True), ("http://127.0.0.1:8000", False)],
)
async def test_the_cookie_is_secure_except_for_an_origin_over_http_on_this_computer(
    github_app, origin, secure
):
    """A server Switch Console runs is reached over plain http on loopback,
    where a browser drops a Secure cookie and nothing in between reads it.
    The App's origin decides, not the URL a proxy reached the server at."""
    client, github, _, _ = github_app
    github.origin = origin
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client._transport.app),
        base_url="http://127.0.0.1:8000",
    ) as local:
        started = await local.post(
            BASE + "/flows",
            json={
                "port": 12345,
                "state": secrets.token_urlsafe(32),
                "completion_secret": SECRET,
            },
        )
        assert started.status_code == 200, started.text
        authorized = await local.get(
            urlsplit(started.json()["url"]).path, params={"state": started.json()["id"]}
        )
    cookie = authorized.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert ("Secure" in cookie) is secure


async def test_callback_rejects_missing_cookie_and_replayed_completion(github_app):
    client, github, _, _ = github_app
    flow_id = await authorize(client)
    cookies = dict(client.cookies)
    client.cookies.clear()
    response = await client.get(
        BASE + "/callback", params={"state": flow_id, "code": "SYNTHETIC-CODE"}
    )
    assert response.status_code == 400
    github.exchange.assert_not_called()
    client.cookies.update(cookies)
    await relay(client, flow_id)
    wrong = await client.post(
        BASE + f"/flows/{flow_id}/complete",
        json={"code": "SYNTHETIC-CODE", "completion_secret": "x" * 43},
    )
    assert wrong.status_code == 400
    github.exchange.assert_not_called()
    assert (await complete(client, flow_id)).status_code == 200
    assert (await complete(client, flow_id)).status_code == 400
    assert github.exchange.await_count == 1
    assert (
        await client.get(BASE + "/authorize", params={"state": flow_id})
    ).status_code == 400


async def test_flow_is_bound_to_initiating_user_and_tenant(github_app):
    client, github, identity, _ = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    identity["user"] = SimpleNamespace(id="different-user")
    assert (await client.get(BASE + f"/flows/{flow_id}")).status_code == 404
    assert (await complete(client, flow_id)).status_code == 404
    identity["user"] = SimpleNamespace(id="github-user")
    # Another workspace does not see the flow at all.
    with tenant_scope("other-tenant"):
        assert (await complete(client, flow_id)).status_code == 410
    github.exchange.assert_not_called()


async def test_cancel_and_expiry_are_visible(github_app):
    client, github, _, factory = github_app
    flow_id = await authorize(client)
    assert (await client.delete(BASE + f"/flows/{flow_id}")).status_code == 204
    assert (await client.get(BASE + f"/flows/{flow_id}")).status_code == 410
    flow_id = await authorize(client)
    async with factory() as session:
        await session.execute(
            update(SignInFlow)
            .where(SignInFlow.id == flow_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
    assert (await client.get(BASE + f"/flows/{flow_id}")).status_code == 410
    assert (
        await client.get(BASE + "/authorize", params={"state": flow_id})
    ).status_code == 400


async def test_a_state_is_used_once(github_app):
    """As for every other service's sign-in: a reused state is a conflict."""
    client, github, _, _ = github_app
    state = await authorize(client)
    again = await client.post(
        BASE + "/flows",
        json={"port": 12345, "state": state, "completion_secret": SECRET},
    )
    assert again.status_code == 409
    assert "already been used" in again.json()["detail"]
    github.exchange.assert_not_called()


async def test_a_flow_keeps_nothing_secret_in_the_clear(github_app):
    client, _, _, factory = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    assert (await complete(client, flow_id)).status_code == 200
    async with factory() as session:
        row = await session.scalar(select(SignInFlow).where(SignInFlow.id == flow_id))
    assert row is not None
    assert SECRET not in row.completion_secret_hash
    assert "SYNTHETIC-REFRESH" not in (row.encrypted_result or "")
    assert row.browser_nonce_hash is not None
    assert row.account_label == "example-user"


async def test_a_sign_in_started_on_one_process_completes_on_another(
    github_app,
):
    """Every request of the sign-in lands on the other process from the one
    before: start, the browser's two steps, completion and status."""
    _, github, identity, factory = github_app
    first = _process(github, identity, factory, False)
    second = _process(github, identity, factory, False)
    async with httpx.AsyncClient(
        transport=_EachRequestToTheNextProcess(first, second),
        base_url="https://switch.example.com",
    ) as client:
        flow_id = await authorize(client)
        await relay(client, flow_id)
        assert (await complete(client, flow_id)).status_code == 200
        assert (await client.get(BASE + f"/flows/{flow_id}")).json() == {
            "status": "connected",
            "login": "example-user",
            "error": None,
            "warning": None,
        }
        assert (await client.get(BASE)).json()["login"] == "example-user"
    github.exchange.assert_awaited_once()


async def test_two_processes_racing_to_complete_exchange_the_code_once(github_app):
    _, github, identity, factory = github_app
    first = _process(github, identity, factory, False)
    second = _process(github, identity, factory, False)
    async with httpx.AsyncClient(
        transport=_EachRequestToTheNextProcess(first, second),
        base_url="https://switch.example.com",
    ) as client:
        flow_id = await authorize(client)
        await relay(client, flow_id)
        results = await asyncio.gather(
            complete(client, flow_id), complete(client, flow_id)
        )
    assert sorted(r.status_code for r in results) == [200, 400]
    github.exchange.assert_awaited_once()


async def test_refresh_saved_before_repository_failure(github_app):
    client, github, _, factory = github_app
    flow_id = await authorize(client)
    github.exchange.return_value["expires_at"] = 0
    await relay(client, flow_id)
    await complete(client, flow_id)
    github.exchange.return_value = {
        "access_token": "NEW-SYNTHETIC-ACCESS",
        "refresh_token": "NEW-SYNTHETIC-REFRESH",
        "expires_at": time.time() + 3600,
        "refresh_expires_at": time.time() + 7200,
    }
    github.repositories.side_effect = GitHubError("Access unavailable")
    assert (await client.get(BASE)).status_code == 502
    async with factory() as session:
        row = await session.scalar(
            select(ServiceConnection).where(ServiceConnection.service == "github")
        )
        saved = json.loads(TEST_KEYRING.decrypt(row.encrypted_secret))
        assert saved["refresh_token"] == "NEW-SYNTHETIC-REFRESH"


async def test_failed_authorization_preserves_saved_connection(github_app):
    client, github, _, _ = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    await complete(client, flow_id)
    next_id = await authorize(client)
    await relay(client, next_id)
    github.exchange.side_effect = GitHubError("GitHub rejected authorization")
    assert (await complete(client, next_id)).status_code == 400
    assert (await client.get(BASE)).json()["login"] == "example-user"


@pytest.mark.parametrize(
    "change",
    [
        {"port": 80},
        {"port": 65536},
        {"port": True},
        {"host": "evil.example.test"},
        {"path": "/other"},
    ],
)
async def test_loopback_destination_cannot_be_changed(github_app, change):
    client, _, _, _ = github_app
    response = await client.post(
        BASE + "/flows",
        json={"port": 12345, "state": "a" * 43, "completion_secret": SECRET, **change},
    )
    assert response.status_code == 422


async def test_github_identity_cannot_link_to_another_workspace_user(github_app):
    client, github, identity, factory = github_app
    first = await authorize(client)
    await relay(client, first)
    assert (await complete(client, first)).status_code == 200
    async with factory() as session:
        other = User(
            id="other-github-user",
            name="Other",
            email="other@example.com",
            role="user",
            password_hash="unused",
        )
        session.add(other)
        await session.commit()
    identity["user"] = other
    github.exchange.return_value = {
        **github.exchange.return_value,
        "access_token": "SYNTHETIC-SECOND-ACCESS",
    }
    second = await authorize(client)
    await relay(client, second)
    response = await complete(client, second)
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "This GitHub account is already linked to another Switch user in this "
        "Switch workspace. Remove that link first."
    )
    assert (
        "already linked"
        in (await client.get(BASE + f"/flows/{second}")).json()["error"]
    )
    assert response.json()["code"] == "account_linked_elsewhere"
    assert response.json()["retryable"] is False
    async with factory() as session:
        rows = (await session.scalars(select(ServiceConnection))).all()
        assert len(rows) == 1
        assert rows[0].user_id == "github-user"
    # Only the second user's token; the first user's sign-in stays live.
    github.revoke.assert_awaited_once_with("SYNTHETIC-SECOND-ACCESS")


async def _sign_in_as_another_user(github_app):
    """The first user links the GitHub account; a second user then signs in
    to the same account and is refused. Returns the refusal."""
    client, github, identity, factory = github_app
    first = await authorize(client)
    await relay(client, first)
    assert (await complete(client, first)).status_code == 200
    async with factory() as session:
        other = User(
            id="other-github-user",
            name="Other",
            email="other@example.com",
            role="user",
            password_hash="unused",
        )
        session.add(other)
        await session.commit()
    identity["user"] = other
    github.exchange.return_value = {
        **github.exchange.return_value,
        "access_token": "SYNTHETIC-SECOND-ACCESS",
    }
    second = await authorize(client)
    await relay(client, second)
    response = await complete(client, second)
    assert response.status_code == 409
    assert response.json()["code"] == "account_linked_elsewhere"
    return response


async def test_a_github_sign_in_linked_elsewhere_says_when_it_was_not_revoked(
    github_app,
):
    _, github, _, _ = github_app
    github.revoke.side_effect = GitHubError("Synthetic revocation failure")
    response = await _sign_in_as_another_user(github_app)
    assert response.json()["retryable"] is False
    # Removing Switch from the account would end the first user's connection.
    assert response.json()["detail"].endswith(
        " Switch could not revoke the sign-in GitHub just issued."
    )


async def test_a_github_sign_in_linked_elsewhere_survives_a_failed_cleanup(
    github_app, monkeypatch
):
    from switch_core.connections.broker import ServiceBroker

    async def broken(*args, **kwargs):
        raise RuntimeError("synthetic discard failure")

    monkeypatch.setattr(ServiceBroker, "discard_sign_in", broken)
    response = await _sign_in_as_another_user(github_app)
    assert response.json()["code"] == "account_linked_elsewhere"
    assert response.json()["detail"].endswith(
        " Switch could not check the sign-in GitHub just issued."
    )


async def test_callback_is_taken_once_and_a_cancelled_consent_fails(github_app):
    client, github, _, _ = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    response = await client.get(
        BASE + "/callback", params={"state": flow_id, "code": "SYNTHETIC-CODE"}
    )
    assert response.status_code == 400
    flow_id = await authorize(client)
    response = await client.get(
        BASE + "/callback",
        params={
            "state": flow_id,
            "error": "access_denied",
            "error_description": "The user has denied your application access.",
        },
    )
    assert response.status_code == 400
    said = "GitHub sign-in was cancelled or refused: The user has denied your application access."
    assert said in response.text
    flow = (await client.get(BASE + f"/flows/{flow_id}")).json()
    assert (flow["status"], flow["error"]) == ("failed", said)
    github.exchange.assert_not_called()


async def test_a_callback_url_github_refuses_fails_with_what_github_said(github_app):
    """GitHub reports an App whose callback URL does not match by sending the
    browser back with an error, not by refusing the authorize page."""
    client, github, _, _ = github_app
    flow_id = await authorize(client)
    cookies = dict(client.cookies)
    client.cookies.clear()
    refusal = {
        "state": flow_id,
        "error": "redirect_uri_mismatch",
        "error_description": (
            "The <code>redirect_uri</code> MUST match the registered callback URL "
            "for this application."
        ),
    }
    stranger = await client.get(BASE + "/callback", params=refusal)
    assert "Sign-in was interrupted" in stranger.text
    assert (await client.get(BASE + f"/flows/{flow_id}")).json()["status"] == "pending"
    client.cookies.update(cookies)
    response = await client.get(BASE + "/callback", params=refusal)
    said = (
        "GitHub refused the sign-in: The redirect_uri MUST match the registered "
        "callback URL for this application."
    )
    assert response.status_code == 400
    assert f"<p>{said} Return to Switch Console.</p>" in response.text
    assert (await client.get(BASE + f"/flows/{flow_id}")).json()["error"] == said
    github.exchange.assert_not_called()


async def test_concurrent_refresh_exchanges_once_and_saves_on_cancel(github_app):
    client, github, _, factory = github_app
    flow_id = await authorize(client)
    github.exchange.return_value["expires_at"] = 0
    await relay(client, flow_id)
    await complete(client, flow_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def refresh(data):
        entered.set()
        await release.wait()
        return {
            "access_token": "NEW-SYNTHETIC-ACCESS",
            "refresh_token": "NEW-SYNTHETIC-REFRESH",
            "expires_at": time.time() + 3600,
            "refresh_expires_at": time.time() + 7200,
        }

    github.exchange.reset_mock()
    github.exchange.side_effect = refresh
    first = asyncio.create_task(client.get(BASE))
    await asyncio.wait_for(entered.wait(), 5)
    # The second shares the fetch under way rather than starting its own; the
    # cancelled first must not take that fetch, or its new sign-in, with it.
    second = asyncio.create_task(client.get(BASE))
    await asyncio.sleep(0.2)
    assert not second.done()
    first.cancel()
    await asyncio.sleep(0)
    first.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await second).status_code == 200
    github.exchange.assert_awaited_once()
    async with factory() as session:
        row = await session.scalar(
            select(ServiceConnection).where(ServiceConnection.service == "github")
        )
        saved = json.loads(TEST_KEYRING.decrypt(row.encrypted_secret))
        assert saved["refresh_token"] == "NEW-SYNTHETIC-REFRESH"


async def test_disconnect_finishes_and_warns_when_github_revoke_fails(github_app):
    client, github, _, factory = github_app
    flow = await authorize(client)
    await relay(client, flow)
    assert (await complete(client, flow)).status_code == 200
    github.revoke.side_effect = GitHubError("Synthetic revocation failure")
    result = await client.delete(BASE)
    assert result.status_code == 200
    assert "GitHub settings" in result.json()["warning"]
    async with factory() as session:
        assert (
            await session.scalar(
                select(ServiceConnection).where(ServiceConnection.service == "github")
            )
            is None
        )


async def test_disconnect_works_once_the_app_is_removed(github_app):
    client, github, _, factory = github_app
    flow = await authorize(client)
    await relay(client, flow)
    assert (await complete(client, flow)).status_code == 200
    # As `install_github_app(state, None)` and the broker leave the server.
    state = client._transport.app.state
    state.github_connections = None
    state.service_broker.replace_adapter("github", None)
    result = await client.delete(BASE)
    assert result.status_code == 200
    assert result.json()["warning"] == (
        "GitHub is not set up here, so Switch could not revoke the "
        "sign-in. Revoke it at GitHub."
    )
    github.revoke.assert_not_called()
    async with factory() as session:
        assert (
            await session.scalar(
                select(ServiceConnection).where(ServiceConnection.service == "github")
            )
            is None
        )


@pytest.mark.parametrize(
    ("public_url", "reason"),
    [
        (
            "https://switch.example.com",
            "GitHub's connector app isn't set up on this server yet. "
            "Whoever runs Switch can set it up.",
        ),
        (
            "http://switch.example.com",
            "GitHub can't be used here: it needs Switch to have an https address, "
            "or an http one on your own computer (localhost or 127.0.0.1).",
        ),
    ],
)
async def test_with_no_app_every_sign_in_route_says_why_github_cannot_be_used(
    github_app, public_url, reason
):
    client, _, _, factory = github_app
    # Started while the App was there, so the browser has a step to take.
    started = await _start(client)
    assert started.status_code == 200, started.text
    client._transport.app.state.github_connections = None
    _rebroker(client, factory, adapters={}, disabled={}, public_url=public_url)
    # Where the person stands still reads, with nothing to install: a pasted
    # token connects GitHub without the App.
    status = await client.get(BASE)
    assert status.status_code == 200, status.text
    assert status.json() == {
        "status": "not_connected",
        "install_url": None,
        "app": None,
        "can_revoke": False,
    }
    answer = await _start(client)
    assert answer.status_code == 503
    assert answer.json()["detail"] == reason
    left = await client.get(BASE + "/authorize", params={"state": started.json()["id"]})
    assert left.status_code == 503
    assert html.escape(reason) in left.text


@pytest.mark.parametrize("status", [204, 404, 422])
async def test_oauth_revocation_deletes_only_the_selected_token(
    github_app, monkeypatch, status
):
    _, github, _, _ = github_app
    request = AsyncMock(return_value=httpx.Response(status))
    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    await GitHubConnections.revoke(github, "SYNTHETIC-OLD-ACCESS")
    assert request.call_args.args == (
        "DELETE",
        "https://api.github.com/applications/example-client/token",
    )
    assert request.call_args.kwargs["json"] == {"access_token": "SYNTHETIC-OLD-ACCESS"}


async def test_relink_queues_existing_installation_tokens(github_app, monkeypatch):
    client, github, identity, factory = github_app
    first = await authorize(client)
    await relay(client, first)
    assert (await complete(client, first)).status_code == 200
    async with factory() as session:
        issued = ServiceTokenIssuance(
            grant_id="grant",
            agent_id="agent",
            owner_id=identity["user"].id,
            service="github",
            principal="agent_key",
            controller_id=None,
            permissions={},
            resources={},
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            token_sha256="0" * 64,
            encrypted_token=TEST_KEYRING.encrypt("SYNTHETIC-INSTALLATION"),
            revoke_requested=False,
            attempts=0,
        )
        session.add(issued)
        await session.commit()
    monkeypatch.setattr(
        GitHubInstallationCredentials,
        "revoke",
        AsyncMock(side_effect=GitHubError("Synthetic outage")),
    )
    github.exchange.return_value = {
        **github.exchange.return_value,
        "access_token": "SYNTHETIC-RELINKED-ACCESS",
    }
    second = await authorize(client)
    await relay(client, second)
    response = await complete(client, second)
    assert response.status_code == 200
    assert response.json()["warning"]
    github.revoke.assert_awaited_once_with("SYNTHETIC-ACCESS")
    async with factory() as session:
        row = await session.get(ServiceTokenIssuance, (require_tenant_id(), issued.id))
        assert row.revoke_requested and row.encrypted_token is not None


GITHUB_REFUSAL = {
    "detail": (
        "GitHub is not enabled in this workspace. Ask a workspace admin; they "
        "switch it on under Connectors in Switch Console."
    ),
    "code": "forbidden",
    "retryable": False,
}


async def _switch_github(factory, user_id: str, enabled: bool) -> None:
    async with factory() as session:
        await WorkspaceServiceStore().set_enabled(session, "github", enabled, user_id)
        await session.commit()


async def _start(client):
    return await client.post(
        BASE + "/flows",
        json={
            "port": 12345,
            "state": secrets.token_urlsafe(32),
            "completion_secret": SECRET,
        },
    )


@pytest.mark.parametrize("github_app", [True], indirect=True)
async def test_start_is_refused_where_the_workspace_switched_github_off(github_app):
    client, github, identity, factory = github_app
    await _switch_github(factory, identity["user"].id, False)
    response = await _start(client)
    assert response.status_code == 403
    assert response.json() == GITHUB_REFUSAL
    async with factory() as session:
        assert await session.scalar(select(SignInFlow)) is None


async def test_with_the_flag_off_the_workspace_switch_is_ignored(github_app):
    client, _, identity, factory = github_app
    await _switch_github(factory, identity["user"].id, False)
    assert (await _start(client)).status_code == 200


@pytest.mark.parametrize("github_app", [True], indirect=True)
async def test_switched_off_mid_flow_the_sign_in_is_revoked_and_not_kept(github_app):
    client, github, identity, factory = github_app
    await _switch_github(factory, identity["user"].id, True)
    flow_id = await authorize(client)
    await relay(client, flow_id)
    await _switch_github(factory, identity["user"].id, False)

    response = await complete(client, flow_id)

    assert response.status_code == 403
    assert response.json() == GITHUB_REFUSAL
    github.revoke.assert_awaited_once_with("SYNTHETIC-ACCESS")
    async with factory() as session:
        flow = await session.scalar(select(SignInFlow).where(SignInFlow.id == flow_id))
        assert flow is not None
        assert (flow.status, flow.encrypted_result) == ("failed", None)
        assert flow.error == GITHUB_REFUSAL["detail"]
        assert await session.scalar(select(ServiceConnection)) is None


SERVER_REFUSAL = {
    "detail": SWITCHED_OFF,
    "code": "forbidden",
    "retryable": False,
}


async def test_with_the_flag_off_the_servers_switch_still_refuses_a_sign_in(
    github_app,
):
    """`DISABLED_SERVICES` is the operator's, and holds whether or not the
    workspace switch applies."""
    client, github, _, factory = github_app
    _rebroker(
        client,
        factory,
        adapters={
            "github": GitHubAdapter(
                CATALOG["github"].definition, github, AsyncMock(), read_only=False
            )
        },
        disabled={"github": SERVER_REFUSAL["detail"]},
        public_url=None,
    )
    response = await _start(client)
    assert response.status_code == 403
    assert response.json() == SERVER_REFUSAL
    async with factory() as session:
        assert await session.scalar(select(SignInFlow)) is None


async def test_switched_off_on_the_server_mid_flow_the_sign_in_is_revoked(
    github_app,
):
    """A restart with GitHub in `DISABLED_SERVICES` while someone is at
    GitHub: the sign-in GitHub then issues is revoked, not left live."""
    client, github, _, factory = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    _rebroker(
        client,
        factory,
        adapters={
            "github": GitHubAdapter(
                CATALOG["github"].definition, github, AsyncMock(), read_only=False
            )
        },
        disabled={"github": SERVER_REFUSAL["detail"]},
        public_url=None,
    )

    response = await complete(client, flow_id)

    assert response.status_code == 403
    assert response.json() == SERVER_REFUSAL
    github.revoke.assert_awaited_once_with("SYNTHETIC-ACCESS")
    async with factory() as session:
        flow = await session.scalar(select(SignInFlow).where(SignInFlow.id == flow_id))
        assert flow is not None
        assert (flow.status, flow.encrypted_result) == ("failed", None)
        assert flow.error == SERVER_REFUSAL["detail"]
        assert await session.scalar(select(ServiceConnection)) is None


async def test_the_connection_records_the_apps_client(github_app):
    client, _, _, factory = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    assert (await complete(client, flow_id)).status_code == 200
    async with factory() as session:
        row = await session.scalar(
            select(ServiceConnection).where(ServiceConnection.service == "github")
        )
    assert row.oauth_client_id == "example-client"


async def test_an_app_replaced_during_the_sign_in_is_refused(github_app):
    """The sign-in carried over to an App with another client: its code was
    issued to the old one, so it is refused before GitHub is asked."""
    client, github, _, _ = github_app
    flow_id = await authorize(client)
    await relay(client, flow_id)
    github.client_id = "another-client"
    response = await complete(client, flow_id)
    assert response.status_code == 400
    assert response.json()["detail"] == (
        "The GitHub App changed during your sign-in. Start it again."
    )
    github.exchange.assert_not_called()


def _organization_github(client_id: str) -> GitHubConnections:
    """An organization's own GitHub App, called back at the server's address."""
    github = GitHubConnections(
        client_id=client_id,
        client_secret="SYNTHETIC-ORGANIZATION",
        slug="organization-app",
        origin="https://switch.example.com",
    )
    github.exchange = AsyncMock(
        return_value={
            "access_token": "SYNTHETIC-ORG-ACCESS",
            "refresh_token": "SYNTHETIC-ORG-REFRESH",
            "expires_at": time.time() + 3600,
            "refresh_expires_at": time.time() + 7200,
        }
    )
    github.revoke = AsyncMock()
    github.request = AsyncMock(return_value={"id": 321, "login": "org-user"})
    return github


class _Organizations:
    """Organizations' apps on: the App the workspace's organization saved,
    or None, and which workspace each lookup was for."""

    def __init__(self, app: OrganizationApp | None) -> None:
        self.app = app
        self.tenants: list[str] = []

    async def for_workspace(self, session, tenant_id: str, service: str):
        self.tenants.append(tenant_id)
        return self.app if service == "github" else None


def _saved(
    github: GitHubConnections | None, problem: str | None = None
) -> OrganizationApp:
    return OrganizationApp(
        organization_id="org-example",
        adapter=None
        if github is None
        else GitHubAdapter(
            CATALOG["github"].definition, github, AsyncMock(), read_only=False
        ),
        github_app=None if github is None else GitHubApp(github, None, ()),
        problem=problem,
        changed_at=datetime.now(UTC),
    )


async def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://switch.example.com"
    )


class TestOrganizationsApp:
    async def test_a_workspace_signs_in_through_its_organizations_app(
        self, github_app
    ) -> None:
        _, server_github, identity, factory = github_app
        own = _organization_github("organization-client")
        organizations = _Organizations(_saved(own))
        # The server has no App of its own: the organization's is all there is.
        app = _process(None, identity, factory, False, organizations)
        app.state.github_connections = None

        async with await _client(app) as client:
            # The Connectors page names whose App it is.
            assert (await client.get(BASE)).json()["app"] == {
                "slug": "organization-app",
                "url": "https://github.com/apps/organization-app",
                "source": "organization",
            }
            state = secrets.token_urlsafe(32)
            started = await client.post(
                BASE + "/flows",
                json={"port": 12345, "state": state, "completion_secret": SECRET},
            )
            assert started.status_code == 200, started.text
            left = await client.get(started.json()["url"])
            assert parse_qs(urlsplit(left.headers["location"]).query)["client_id"] == [
                "organization-client"
            ]
            await relay(client, state)
            completed = await complete(client, state)
            assert completed.status_code == 200, completed.text
            assert (await client.get(BASE + f"/flows/{state}")).json()[
                "status"
            ] == "connected"

        own.exchange.assert_awaited_once()
        server_github.exchange.assert_not_awaited()
        flow_tenant = organizations.tenants[1]
        assert set(organizations.tenants) == {flow_tenant}
        async with factory() as session:
            row = await session.scalar(
                select(ServiceConnection).where(ServiceConnection.service == "github")
            )
        assert row is not None and row.oauth_client_id == "organization-client"

    async def test_an_unusable_organization_app_is_refused_not_replaced(
        self, github_app
    ) -> None:
        _, server_github, identity, factory = github_app
        problem = "Your organization's GitHub app can't be used: it is broken."
        app = _process(
            server_github,
            identity,
            factory,
            False,
            _Organizations(_saved(None, problem)),
        )

        async with await _client(app) as client:
            refused = await client.post(
                BASE + "/flows",
                json={
                    "port": 12345,
                    "state": secrets.token_urlsafe(32),
                    "completion_secret": SECRET,
                },
            )

        assert refused.status_code == 503
        assert refused.json()["detail"] == problem

    async def test_a_token_works_where_the_organizations_app_is_unusable(
        self, github_app, monkeypatch
    ) -> None:
        _, server_github, identity, factory = github_app
        problem = "Your organization's GitHub app can't be used: it is broken."
        app = _process(
            server_github,
            identity,
            factory,
            False,
            _Organizations(_saved(None, problem)),
        )
        broker: ServiceBroker = app.state.service_broker
        monkeypatch.setattr(
            github_adapter,
            "token_owner",
            AsyncMock(return_value=TokenOwner(1001, "ada-gh", expires=True)),
        )

        async with await _client(app) as client:
            before = await client.get(BASE)
            async with factory() as session:
                standing = await broker.standing(session, "github")
                checked = await broker.check_paste(
                    session, "github", "token", {"pat": "github_pat_SYNTHETIC"}, {}
                )
            async with factory() as session:
                await broker.connect(
                    session,
                    user_id=identity["user"].id,
                    service="github",
                    consent="write",
                    granted_scopes=[],
                    account_id=checked.account_id,
                    external_identity=checked.label,
                    secret=checked.secret,
                    oauth_client_id=None,
                    method="token",
                    choices={},
                )
            after = await client.get(BASE)

        # Signing in is refused with the organization's reason; the token,
        # which goes through no App, connects GitHub and reads as connected.
        assert standing.unavailable is None
        assert standing.sign_in_unavailable is not None
        assert standing.sign_in_unavailable.reason == problem
        assert before.status_code == 200, before.text
        assert before.json()["install_url"] is None
        assert after.status_code == 200, after.text
        assert (after.json()["status"], after.json()["method"]) == (
            "connected",
            "token",
        )

    async def test_a_sign_in_begun_under_another_app_is_refused_at_authorize(
        self, github_app
    ) -> None:
        _, server_github, identity, factory = github_app
        organizations = _Organizations(None)
        app = _process(server_github, identity, factory, False, organizations)

        async with await _client(app) as client:
            state = secrets.token_urlsafe(32)
            started = await client.post(
                BASE + "/flows",
                json={"port": 12345, "state": state, "completion_secret": SECRET},
            )
            assert started.status_code == 200
            # The organization saves its own App while the browser is on its way.
            organizations.app = _saved(_organization_github("organization-client"))
            left = await client.get(started.json()["url"])
            polled = (await client.get(BASE + f"/flows/{state}")).json()

        assert left.status_code == 400
        assert APP_CHANGED in left.text
        assert polled["status"] == "failed"
        assert polled["error"] == APP_CHANGED

    async def test_a_web_sign_in_whose_app_changes_before_the_return_fails_with_why(
        self, github_app
    ) -> None:
        """The code GitHub issued is for the App the flow left through: one
        saved in its place meanwhile would be refused at GitHub, less clearly."""
        _, server_github, identity, factory = github_app
        organizations = _Organizations(None)
        app = _process(server_github, identity, factory, False, organizations)

        async with await _client(app) as client:
            client.cookies.set(
                "switch_auth", await _signed_in(factory, identity["user"])
            )
            started = await client.post(BASE + "/flows/web")
            state = started.json()["id"]
            left = await client.get(started.json()["url"])
            assert left.status_code == 307
            organizations.app = _saved(_organization_github("organization-client"))
            returned = await client.get(
                BASE + "/callback", params={"state": state, "code": "SYNTHETIC-CODE"}
            )
            polled = (await client.get(BASE + f"/flows/{state}")).json()

        assert returned.headers["location"] == f"/connectors/github?sign_in={state}"
        assert (polled["status"], polled["error"]) == ("failed", APP_CHANGED)
        server_github.exchange.assert_not_called()

    async def test_an_app_unusable_by_authorize_fails_the_flow_with_its_problem(
        self, github_app
    ) -> None:
        _, server_github, identity, factory = github_app
        organizations = _Organizations(None)
        app = _process(server_github, identity, factory, False, organizations)
        problem = "Your organization's GitHub app can't be used: it is <broken>."

        async with await _client(app) as client:
            state = secrets.token_urlsafe(32)
            started = await client.post(
                BASE + "/flows",
                json={"port": 12345, "state": state, "completion_secret": SECRET},
            )
            assert started.status_code == 200
            organizations.app = _saved(None, problem)
            left = await client.get(started.json()["url"])
            polled = (await client.get(BASE + f"/flows/{state}")).json()

        assert left.status_code == 503
        assert left.headers["content-type"].startswith("text/html")
        assert left.headers["cache-control"] == "no-store"
        assert "it is &lt;broken&gt;." in left.text
        assert polled["status"] == "failed"
        assert polled["error"] == problem

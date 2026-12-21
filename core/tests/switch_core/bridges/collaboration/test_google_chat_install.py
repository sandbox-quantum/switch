"""Connecting a Google Workspace organisation to the shared Google Chat app:
the organisation is the one Google says the signed-in person administers, and
nobody but an administrator can connect one."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from switch_core.bridges.collaboration.google_chat import install as install_module
from switch_core.bridges.collaboration.google_chat.adapter import (
    GoogleChatConnectionConfig,
)
from switch_core.bridges.collaboration.google_chat.install import (
    CUSTOMER_SCOPE,
    CUSTOMER_URL,
    TOKEN_URL,
    GoogleChatAppInstaller,
)
from switch_core.bridges.collaboration.install import (
    InstallGrant,
    MessagingInstallError,
)
from switch_core.outbound import OutboundPolicy

REDIRECT = "https://switch.example/messaging/google_chat/oauth/callback"
Handler = Callable[[httpx.Request], httpx.Response]


def _installer() -> GoogleChatAppInstaller:
    return GoogleChatAppInstaller(
        client_id="client-id",
        client_secret="client-secret",
        outbound_policy=OutboundPolicy.parse(""),
    )


def _google(
    monkeypatch: pytest.MonkeyPatch,
    *,
    token: Handler | None = None,
    customer: Handler | None = None,
) -> list[httpx.Request]:
    """Stand in for Google: answer the code exchange and the Admin SDK, and
    return the requests that were made."""
    seen: list[httpx.Request] = []

    def default_token(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"access_token": "an-access-token", "scope": CUSTOMER_SCOPE}
        )

    def default_customer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "C03g7vnki", "customerDomain": "a.org"})

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if str(request.url) == TOKEN_URL:
            return (token or default_token)(request)
        if str(request.url) == CUSTOMER_URL:
            return (customer or default_customer)(request)
        raise AssertionError(f"unexpected request to {request.url}")

    @asynccontextmanager
    async def client(*args: Any, **kwargs: Any) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            yield http

    monkeypatch.setattr(install_module, "guarded_async_client", client)
    return seen


class TestTheSignIn:
    def test_it_asks_google_for_the_one_permission_and_keeps_nothing(self) -> None:
        url = urlsplit(_installer().authorize_url(state="s-1", redirect_uri=REDIRECT))
        query = {key: value[0] for key, value in parse_qs(url.query).items()}

        assert f"{url.scheme}://{url.netloc}{url.path}" == install_module.AUTHORIZE_URL
        assert query == {
            "client_id": "client-id",
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "scope": CUSTOMER_SCOPE,
            "state": "s-1",
            "access_type": "online",
            "prompt": "select_account",
        }

    def test_a_cancelled_sign_in_says_who_has_to_sign_in(self) -> None:
        message = _installer().describe_callback_error(
            error="access_denied", description=None
        )
        assert "administrator of your Google Workspace" in message


class TestRedeeming:
    @pytest.mark.asyncio
    async def test_the_organisation_is_the_one_google_says_the_admin_administers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _google(monkeypatch)

        grant = await _installer().redeem(code="a-code", redirect_uri=REDIRECT)

        assert grant == InstallGrant(
            external_workspace_id="C03g7vnki",
            workspace_name="a.org",
            bot_token=None,
            scopes=CUSTOMER_SCOPE,
            platform_data={},
        )
        exchange, lookup = seen
        sent = parse_qs(exchange.content.decode())
        assert sent["code"] == ["a-code"]
        assert sent["redirect_uri"] == [REDIRECT]
        assert sent["client_secret"] == ["client-secret"]
        assert lookup.headers["authorization"] == "Bearer an-access-token"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 403, 404])
    async def test_someone_who_is_not_an_administrator_connects_nothing(
        self, monkeypatch: pytest.MonkeyPatch, status: int
    ) -> None:
        _google(
            monkeypatch,
            customer=lambda request: httpx.Response(
                status, json={"error": {"status": "PERMISSION_DENIED"}}
            ),
        )
        with pytest.raises(MessagingInstallError, match="Only an administrator"):
            await _installer().redeem(code="a-code", redirect_uri=REDIRECT)

    @pytest.mark.asyncio
    async def test_a_sign_in_that_withheld_the_permission_connects_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _google(
            monkeypatch,
            token=lambda request: httpx.Response(
                200, json={"access_token": "an-access-token", "scope": "openid"}
            ),
        )
        with pytest.raises(MessagingInstallError, match="did not allow Switch"):
            await _installer().redeem(code="a-code", redirect_uri=REDIRECT)
        # The Admin SDK is not asked with a token that was not given the scope.
        assert [str(request.url) for request in seen] == [TOKEN_URL]

    @pytest.mark.asyncio
    async def test_a_refused_code_names_googles_error_and_not_its_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _google(
            monkeypatch,
            token=lambda request: httpx.Response(
                400,
                json={"error": "invalid_grant", "error_description": "echo: a-code"},
            ),
        )
        with pytest.raises(MessagingInstallError) as refused:
            await _installer().redeem(code="a-code", redirect_uri=REDIRECT)
        assert "invalid_grant" in str(refused.value)
        assert "a-code" not in str(refused.value)

    @pytest.mark.asyncio
    async def test_google_failing_is_not_read_as_not_an_administrator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _google(monkeypatch, customer=lambda request: httpx.Response(503))
        with pytest.raises(MessagingInstallError, match="could not say"):
            await _installer().redeem(code="a-code", redirect_uri=REDIRECT)

    @pytest.mark.asyncio
    async def test_an_answer_that_names_no_organisation_connects_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _google(monkeypatch, customer=lambda request: httpx.Response(200, json={}))
        with pytest.raises(MessagingInstallError, match="named no organisation"):
            await _installer().redeem(code="a-code", redirect_uri=REDIRECT)


class TestTheBridgeItMakes:
    def test_the_grant_becomes_a_bridge_on_the_shared_app(self) -> None:
        installer = _installer()
        grant = InstallGrant(
            external_workspace_id="C03g7vnki",
            workspace_name="a.org",
            bot_token=None,
            scopes=CUSTOMER_SCOPE,
            platform_data={},
        )
        connection_config = installer.connection_config(grant)

        config = GoogleChatConnectionConfig.model_validate(connection_config)
        assert config.shared
        assert config.customer_id == "C03g7vnki"
        assert installer.workspace_of_bridge(connection_config) == "C03g7vnki"

    def test_a_bridge_on_a_workspaces_own_app_is_no_install(self) -> None:
        own = {"project_id": "p", "subscription_id": "s", "customer_id": "C1"}
        assert _installer().workspace_of_bridge(own) is None

    def test_it_has_no_webhook(self) -> None:
        installer = _installer()
        assert installer.webhook_endpoints == frozenset()
        with pytest.raises(NotImplementedError):
            installer.workspace_of_event({})

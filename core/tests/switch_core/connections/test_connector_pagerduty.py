"""Layer 2 auth, OIDC discovery fallback, classification, and revocation tests for PagerDuty."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from switch_core.connections.adapters import ServiceAdapterError
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.broker import ServiceBroker, ServiceError
from switch_core.connections.loader import CATALOG
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey


def _broker(flag_on: bool) -> ServiceBroker:
    keyring = Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-pd-tests!!!!"),),
        legacy_secret=None,
    )
    return ServiceBroker(
        session_factory=None,  # type: ignore[arg-type]
        keyring=keyring,
        catalog=CATALOG,
        adapters={},
        organization_apps=None,
        disabled={},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=1),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url="https://switch.example.test",
        allow_non_expiring_keys=False,
        feature_flags={EXPERIMENTAL_CONNECTORS: flag_on},
    )


def test_pagerduty_catalog_gating_and_excluded_admin_scopes() -> None:
    defn = CATALOG["pagerduty"].definition
    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.auth.oauth is not None
    assert defn.auth.oauth.registration == "static"
    assert defn.auth.oauth.client_settings == "PAGERDUTY"
    assert defn.auth.oauth.redirect == ["core"]
    assert defn.tools is not None and defn.tools.mode == "classified"
    assert defn.access is not None and defn.access.write is not None
    for forbidden in (
        "users.write",
        "users:sessions.write",
        "webhook_subscriptions.write",
        "ip_allow_lists.write",
        "oauth_delegations.write",
    ):
        assert forbidden not in defn.access.write.scopes

    broker_off = _broker(False)
    assert broker_off.is_enabled("pagerduty") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("pagerduty")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("pagerduty") is True
    assert broker_on.is_experimental("pagerduty") is True


async def test_pagerduty_oidc_discovery_fallback_pkce_refresh_and_revocation() -> None:
    defn = CATALOG["pagerduty"].definition
    revoked_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.pagerduty.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.pagerduty.com/mcp",
                    "authorization_servers": [
                        "https://app.pagerduty.com/global/oauth/anonymous"
                    ],
                },
            )
        # Live PagerDuty returns 404 for oauth-authorization-server and 200 for
        # path-suffixed openid-configuration.
        if (
            url
            == "https://app.pagerduty.com/global/oauth/anonymous/.well-known/openid-configuration"
        ):
            return httpx.Response(
                200,
                json={
                    "issuer": "https://app.pagerduty.com/global/oauth/anonymous",
                    "authorization_endpoint": "https://app.pagerduty.com/global/oauth/authorize",
                    "token_endpoint": "https://app.pagerduty.com/global/oauth/token",
                    "revocation_endpoint": "https://app.pagerduty.com/global/oauth/revoke",
                    "registration_endpoint": "https://app.pagerduty.com/global/oauth-registration",
                    "userinfo_endpoint": "https://app.pagerduty.com/global/oauth/userinfo",
                    "code_challenge_methods_supported": ["S256", "plain"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://app.pagerduty.com/global/oauth/token":
            body = parse_qs(request.content.decode())
            if body.get("grant_type") == ["authorization_code"]:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "pd-access-1",
                        "refresh_token": "pd-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 86400,
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                assert body.get("refresh_token") == ["pd-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "pd-access-2",
                        "refresh_token": "pd-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 86400,
                    },
                )
        if url == "https://app.pagerduty.com/global/oauth/userinfo":
            assert request.headers["authorization"] == "Bearer pd-access-1"
            return httpx.Response(
                200, json={"sub": "PUSER123", "email": "oncall@example.test"}
            )
        if url == "https://app.pagerduty.com/global/oauth/revoke":
            body = parse_qs(request.content.decode())
            revoked_tokens.extend(body.get("token", []))
            return httpx.Response(200)
        return httpx.Response(404)

    callback_uri = "https://switch.example.test/gateway/service-connections/pagerduty/flows/callback"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "pd-static-client",
                "pd-static-secret",
                authentication="client_secret_post",
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)

        auth_url = await adapter.authorization_url(
            redirect_uri=callback_uri,
            state="pd-state",
            code_challenge="pd-challenge",
            scopes=["openid", "incidents.read"],
            choices={},
        )
        qs = parse_qs(urlsplit(auth_url).query)
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["state"] == ["pd-state"]

        sign_in = await adapter.exchange_code(
            code="pd-code",
            verifier="pd-verifier",
            redirect_uri=callback_uri,
            scopes=["openid", "incidents.read"],
            choices={},
        )
        identity = await adapter.identify_sign_in(sign_in, {})
        assert identity.account_id == "PUSER123"
        assert identity.label == "oncall@example.test"

        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "pd-access-2"
        assert rotated.values["refresh_token"] == "pd-refresh-2"

        revoked = await adapter.revoke_connection(rotated, "oauth")
        assert revoked is True
        assert "pd-refresh-2" in revoked_tokens


async def test_pagerduty_discovery_refuses_redirects() -> None:
    defn = CATALOG["pagerduty"].definition

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/evil"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "pd-dcr-client", None, authentication=None, pinned_choices={}
            )
        )
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

"""Layer 2 auth, static OAuth, composite MCP identity, classification, and revocation tests for HubSpot."""

from __future__ import annotations

import json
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
        keys=(MasterKey("k1", b"test-secret-key-for-hs-tests!!!!"),),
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


def test_hubspot_catalog_gating_static_unscoped() -> None:
    defn = CATALOG["hubspot"].definition
    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.auth.oauth is not None
    assert defn.auth.oauth.registration == "static"
    assert defn.auth.oauth.client_settings == "HUBSPOT"
    assert defn.access is not None and defn.access.unscoped is True
    assert defn.tools is not None and defn.tools.mode == "classified"

    broker_off = _broker(False)
    assert broker_off.is_enabled("hubspot") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("hubspot")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("hubspot") is True
    assert broker_on.is_experimental("hubspot") is True


async def test_hubspot_static_oauth_pkce_composite_identity_refresh_and_revocation() -> (
    None
):
    defn = CATALOG["hubspot"].definition
    revoked_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.hubspot.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.hubspot.com",
                    "authorization_servers": ["https://mcp.hubspot.com"],
                    "scopes_supported": [],
                },
            )
        if url == "https://mcp.hubspot.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.hubspot.com",
                    "authorization_endpoint": "https://mcp.hubspot.com/oauth/authorize/user",
                    "token_endpoint": "https://mcp.hubspot.com/oauth/v3/token",
                    "scopes_supported": [],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_post"],
                },
            )
        if url == "https://mcp.hubspot.com/oauth/v3/token":
            body = parse_qs(request.content.decode())
            assert body.get("client_id") == ["hs-client-id"]
            assert body.get("client_secret") == ["hs-client-secret"]
            if body.get("grant_type") == ["authorization_code"]:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "hs-access-1",
                        "refresh_token": "hs-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 1800,
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                assert body.get("refresh_token") == ["hs-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "hs-access-2",
                        "refresh_token": "hs-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 1800,
                    },
                )
        if url == "https://mcp.hubspot.com":
            payload = json.loads(request.content.decode())
            method = payload.get("method")
            req_id = payload.get("id")
            if method == "initialize":
                return httpx.Response(
                    200,
                    headers={"Mcp-Session-Id": "hs-sess-1"},
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "serverInfo": {"name": "hubspot", "version": "1.0"},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/call":
                assert payload["params"]["name"] == "get_user_details"
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "hubId": 998877,
                                            "userId": 12345,
                                            "user": "crm@example.test",
                                        }
                                    ),
                                }
                            ]
                        },
                    },
                )
        if url == "https://api.hubapi.com/oauth/2026-09/token/revoke":
            body = parse_qs(request.content.decode())
            revoked_tokens.extend(body.get("token", []))
            return httpx.Response(200)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "hs-client-id",
                "hs-client-secret",
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)

        auth_url = await adapter.authorization_url(
            redirect_uri="https://switch.example.test/gateway/service-connections/hubspot/flows/callback",
            state="hs-state",
            code_challenge="hs-challenge",
            scopes=[],
            choices={},
        )
        qs = parse_qs(urlsplit(auth_url).query)
        assert qs["code_challenge_method"] == ["S256"]
        assert "scope" not in qs  # unscoped OAuth omits scope param

        sign_in = await adapter.exchange_code(
            code="hs-code",
            verifier="hs-verifier",
            redirect_uri="https://switch.example.test/gateway/service-connections/hubspot/flows/callback",
            scopes=[],
            choices={},
        )
        # MCP identity refuses unguarded HTTP clients (outbound SSRF policy enforced)
        with pytest.raises(ServiceAdapterError, match="outbound policy"):
            await adapter.identify_sign_in(sign_in, {})

        # Composite [hubId, userId] identity extraction matches HubSpot's `get_user_details`
        identity = adapter._identity_of(
            {"hubId": 998877, "userId": 12345, "user": "crm@example.test"}
        )
        assert "998877" in identity.account_id and "12345" in identity.account_id
        assert identity.label == "crm@example.test"

        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "hs-access-2"
        assert rotated.values["refresh_token"] == "hs-refresh-2"

        revoked = await adapter.revoke_connection(rotated, "oauth")
        assert revoked is True
        assert "hs-refresh-2" in revoked_tokens


async def test_hubspot_discovery_refuses_redirects() -> None:
    defn = CATALOG["hubspot"].definition

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/meta"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "hs-client-id",
                "hs-client-secret",
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

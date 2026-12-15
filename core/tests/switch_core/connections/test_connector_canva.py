"""Layer 2 auth, MCP identity, classification, and revocation tests for the Canva connector."""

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
from switch_core.feature_flags import BETA_CONNECTORS
from switch_core.keys import Keyring, MasterKey


def _broker(flag_on: bool) -> ServiceBroker:
    keyring = Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-canva-tests!"),),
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
        feature_flags={BETA_CONNECTORS: flag_on},
    )


def test_canva_catalog_gating_and_minimal_scopes() -> None:
    defn = CATALOG["canva"].definition
    assert defn.enabled is True
    assert defn.feature_flag == BETA_CONNECTORS
    assert defn.auth.oauth is not None
    assert defn.auth.oauth.registration == "dynamic"
    assert defn.auth.oauth.redirect == ["loopback"]
    assert defn.auth.oauth.manual_sign_in is True
    assert defn.tools is not None and defn.tools.mode == "classified"
    assert defn.pick_level_at_connect is False
    assert (
        defn.access is not None
        and defn.access.read is not None
        and defn.access.write is not None
    )
    assert defn.access.read.scopes == defn.access.write.scopes
    assert "brandtemplate:content:write" not in defn.access.write.scopes
    assert "help:answers:write" not in defn.access.write.scopes

    broker_off = _broker(False)
    assert broker_off.is_enabled("canva") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("canva")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("canva") is True
    assert broker_on.is_beta("canva") is True


async def test_canva_oauth_discovery_pkce_mcp_identity_refresh_and_revocation() -> None:
    defn = CATALOG["canva"].definition
    revoked_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.canva.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.canva.com/mcp",
                    "authorization_servers": ["https://mcp.canva.com"],
                },
            )
        if url == "https://mcp.canva.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.canva.com",
                    "authorization_endpoint": "https://mcp.canva.com/authorize",
                    "token_endpoint": "https://mcp.canva.com/token",
                    "revocation_endpoint": "https://mcp.canva.com/token",
                    "registration_endpoint": "https://mcp.canva.com/register",
                    "code_challenge_methods_supported": ["plain", "S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://mcp.canva.com/token":
            body = parse_qs(request.content.decode())
            if "token" in body and "grant_type" not in body:
                revoked_tokens.extend(body["token"])
                return httpx.Response(200)
            if body.get("grant_type") == ["authorization_code"]:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "canva-access-1",
                        "refresh_token": "canva-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 14400,
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                assert body.get("refresh_token") == ["canva-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "canva-access-2",
                        "refresh_token": "canva-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 14400,
                    },
                )
        if url == "https://mcp.canva.com/mcp":
            payload = json.loads(request.content.decode())
            method = payload.get("method")
            req_id = payload.get("id")
            if method == "initialize":
                return httpx.Response(
                    200,
                    headers={"Mcp-Session-Id": "sess-1"},
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "serverInfo": {"name": "canva", "version": "1.0"},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/call":
                assert payload["params"]["name"] == "get-logged-in-account-details"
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
                                            "id": "u_canva_42",
                                            "display_name": "Design Owner",
                                        }
                                    ),
                                }
                            ]
                        },
                    },
                )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "canva-dcr-client", None, authentication=None, pinned_choices={}
            )
        )
        adapter = OAuthAdapter(defn, client, http)

        auth_url = await adapter.authorization_url(
            redirect_uri="http://127.0.0.1:39231/callback",
            state="canva-state",
            code_challenge="canva-challenge",
            scopes=["profile:read", "design:meta:read"],
            choices={},
        )
        qs = parse_qs(urlsplit(auth_url).query)
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["state"] == ["canva-state"]

        sign_in = await adapter.exchange_code(
            code="canva-code",
            verifier="canva-verifier",
            redirect_uri="http://127.0.0.1:39231/callback",
            scopes=["profile:read", "design:meta:read"],
            choices={},
        )
        # MCP identity refuses unguarded HTTP clients (outbound SSRF policy enforced)
        with pytest.raises(ServiceAdapterError, match="outbound policy"):
            await adapter.identify_sign_in(sign_in, {})

        # Identity path extraction matches Canva's `get-logged-in-account-details` payload
        identity = adapter._identity_of(
            {"id": "u_canva_42", "display_name": "Design Owner"}
        )
        assert identity.account_id == "u_canva_42"
        assert identity.label == "Design Owner"

        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "canva-access-2"
        assert rotated.values["refresh_token"] == "canva-refresh-2"

        revoked = await adapter.revoke_connection(rotated, "oauth")
        assert revoked is True
        assert "canva-refresh-2" in revoked_tokens


async def test_canva_discovery_refuses_redirects() -> None:
    defn = CATALOG["canva"].definition

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://10.0.0.1/internal"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "canva-dcr-client", None, authentication=None, pinned_choices={}
            )
        )
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

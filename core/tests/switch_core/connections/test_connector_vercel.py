"""Layer 2 auth, classification, and revocation lifecycle tests for the Vercel connector."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from switch_core.connections.adapters import ServiceAdapterError
from switch_core.connections.adapters.oauth import OAuthAdapter
from switch_core.connections.broker import ServiceBroker, ServiceError
from switch_core.connections.loader import CATALOG
from switch_core.connections.oauth_clients import CimdClient, cimd_client_id
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey


def _broker(flag_on: bool) -> ServiceBroker:
    keyring = Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-vercel-tests!"),),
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


def test_vercel_catalog_gating_and_minimal_scopes() -> None:
    defn = CATALOG["vercel"].definition
    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.auth.oauth is not None and defn.auth.oauth.registration == "cimd"
    assert defn.tools is not None and defn.tools.mode == "classified"
    assert defn.access is not None and defn.access.write is not None
    assert "ema_issuer:manage" not in defn.access.write.scopes
    assert "offline_access" in defn.access.write.scopes

    broker_off = _broker(False)
    assert broker_off.is_enabled("vercel") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("vercel")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("vercel") is True
    assert broker_on.is_experimental("vercel") is True


async def test_vercel_oauth_discovery_pkce_refresh_and_revocation() -> None:
    defn = CATALOG["vercel"].definition
    revoked_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.vercel.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.vercel.com/",
                    "authorization_servers": ["https://vercel.com"],
                },
            )
        if url == "https://vercel.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://vercel.com",
                    "authorization_endpoint": "https://vercel.com/oauth/authorize",
                    "token_endpoint": "https://api.vercel.com/login/oauth/token",
                    "revocation_endpoint": "https://api.vercel.com/login/oauth/token/revoke",
                    "registration_endpoint": "https://api.vercel.com/login/oauth/register",
                    "userinfo_endpoint": "https://api.vercel.com/login/oauth/userinfo",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "client_id_metadata_document_supported": True,
                },
            )
        if url == "https://api.vercel.com/login/oauth/token":
            body = parse_qs(request.content.decode())
            if body.get("grant_type") == ["authorization_code"]:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "vercel-access-1",
                        "refresh_token": "vercel-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "openid email offline_access",
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                assert body.get("refresh_token") == ["vercel-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "vercel-access-2",
                        "refresh_token": "vercel-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        if url == "https://api.vercel.com/login/oauth/userinfo":
            assert request.headers["authorization"] == "Bearer vercel-access-1"
            return httpx.Response(
                200, json={"sub": "usr_123", "email": "dev@example.test"}
            )
        if url == "https://api.vercel.com/login/oauth/token/revoke":
            body = parse_qs(request.content.decode())
            revoked_tokens.extend(body.get("token", []))
            return httpx.Response(200)
        return httpx.Response(404)

    expected_client_id = cimd_client_id("https://switch.example.test", "vercel")
    callback_uri = (
        "https://switch.example.test/gateway/service-connections/vercel/flows/callback"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = CimdClient(
            service="vercel", name="Vercel", client_id=expected_client_id
        )
        adapter = OAuthAdapter(defn, client, http)

        auth_url = await adapter.authorization_url(
            redirect_uri=callback_uri,
            state="state-123",
            code_challenge="challenge-abc",
            scopes=["openid", "email", "offline_access"],
            choices={},
        )
        qs = parse_qs(urlsplit(auth_url).query)
        assert qs["client_id"] == [expected_client_id]
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["code_challenge"] == ["challenge-abc"]
        assert qs["state"] == ["state-123"]

        sign_in = await adapter.exchange_code(
            code="auth-code-1",
            verifier="verifier-xyz",
            redirect_uri=callback_uri,
            scopes=["openid", "email", "offline_access"],
            choices={},
        )
        assert sign_in.client_id == expected_client_id
        identity = await adapter.identify_sign_in(sign_in, {})
        assert identity.account_id == "usr_123"
        assert identity.label == "dev@example.test"

        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "vercel-access-2"
        assert rotated.values["refresh_token"] == "vercel-refresh-2"

        revoked = await adapter.revoke_connection(rotated, "oauth")
        assert revoked is True
        assert "vercel-refresh-2" in revoked_tokens


async def test_vercel_discovery_refuses_redirects() -> None:
    defn = CATALOG["vercel"].definition

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        client = CimdClient(
            service="vercel",
            name="Vercel",
            client_id=cimd_client_id("https://switch.example.test", "vercel"),
        )
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

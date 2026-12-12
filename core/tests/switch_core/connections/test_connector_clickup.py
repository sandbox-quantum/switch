"""Layer 2 auth, DCR, classification, revocation, and SSRF tests for the ClickUp connector."""

from __future__ import annotations

import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from switch_core.connections.adapters import (
    ConnectionNotRevocable,
    ServiceAdapterError,
)
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.broker import ServiceBroker, ServiceError
from switch_core.connections.flows import connect_levels
from switch_core.connections.loader import CATALOG
from switch_core.connections.oauth_clients import (
    RegisteredClient,
    core_callback,
    loopback_redirect,
)
from switch_core.connections.registry import ClientRegistration, build_adapters
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey
from switch_core.outbound import OutboundPolicy, OutboundURLRefused


def _keyring() -> Keyring:
    return Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-clickup-test!"),),
        legacy_secret=None,
    )


def _broker(flag_on: bool) -> ServiceBroker:
    return ServiceBroker(
        session_factory=None,  # type: ignore[arg-type]
        keyring=_keyring(),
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


def test_clickup_catalog_schema_gating_scopes_and_tiers() -> None:
    entry = CATALOG["clickup"]
    defn = entry.definition

    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.adapter == "oauth"
    assert defn.auth.type == "oauth"
    assert defn.auth.refresh == "rotating"
    assert defn.auth.oauth is not None
    assert defn.auth.oauth.registration == "dynamic"
    assert defn.auth.oauth.redirect == ["core", "loopback"]
    assert defn.auth.oauth.loopback_ports == [39231, 39232, 39233, 39234, 39235]
    assert defn.auth.oauth.revocation_url is None
    assert defn.auth.oauth.revocation_discovered is False
    assert defn.auth.oauth.remove_access is not None
    assert "Settings → Apps" in defn.auth.oauth.remove_access

    assert defn.auth.identity is not None
    assert defn.auth.identity.url == "https://api.clickup.com/api/v2/user"
    assert defn.auth.identity.account_id == "user.id"
    assert defn.auth.identity.label == "user.email"

    assert defn.mcp is not None
    assert [s.url for s in defn.mcp.servers] == ["https://mcp.clickup.com/mcp"]
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 3600)

    assert defn.pick_level_at_connect is True
    assert connect_levels(defn) == ["read", "write"]
    assert defn.access is not None
    assert defn.access.read is not None and defn.access.read.scopes == ["read"]
    assert defn.access.write is not None and defn.access.write.scopes == [
        "read",
        "write",
    ]

    assert defn.tools is not None and defn.tools.mode == "classified"
    for tool_name in (
        "clickup_delete_task",
        "clickup_merge_tasks",
        "clickup_execute_operator",
    ):
        assert (
            defn.classify_tool(tool_name, read_only_hint=False, destructive_hint=False)
            == "destructive"
        )
    assert (
        defn.classify_tool(
            "clickup_get_task", read_only_hint=True, destructive_hint=False
        )
        == "read"
    )
    assert (
        defn.classify_tool(
            "clickup_create_task", read_only_hint=False, destructive_hint=False
        )
        == "write"
    )

    assert "SKILL.md" in entry.skill_files

    broker_off = _broker(False)
    assert broker_off.is_enabled("clickup") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("clickup")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("clickup") is True
    assert broker_on.is_experimental("clickup") is True


def test_clickup_adapter_registers_loopback_and_core_redirects() -> None:
    reg = ClientRegistration(
        session_factory=async_sessionmaker(),
        keyring=_keyring(),
        public_url="https://switch.example.test",
        server_name="switch.example.test",
    )
    http = httpx.AsyncClient()

    adapters_off = build_adapters(
        CATALOG,
        github_app=None,
        oauth_clients={},
        http=http,
        registration=reg,
        feature_flags={EXPERIMENTAL_CONNECTORS: False},
    )
    assert "clickup" not in adapters_off

    adapters_on = build_adapters(
        CATALOG,
        github_app=None,
        oauth_clients={},
        http=http,
        registration=reg,
        feature_flags={EXPERIMENTAL_CONNECTORS: True},
    )
    adapter = adapters_on["clickup"]
    assert isinstance(adapter, OAuthAdapter)
    client = adapter._client
    assert isinstance(client, RegisteredClient)
    assert client._request["redirect_uris"] == [
        *(loopback_redirect(port) for port in (39231, 39232, 39233, 39234, 39235)),
        core_callback("https://switch.example.test", "clickup"),
    ]
    assert client._request["scope"] == "read write"


async def test_clickup_dcr_pkce_scopes_identity_refresh_and_disconnect() -> None:
    defn = CATALOG["clickup"].definition
    dcr_requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.clickup.com/mcp":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer resource_metadata='
                        '"https://mcp.clickup.com/.well-known/oauth-protected-resource/mcp"'
                    )
                },
            )
        if url == "https://mcp.clickup.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.clickup.com/mcp",
                    "authorization_servers": ["https://mcp.clickup.com"],
                    "scopes_supported": ["read", "write"],
                    "resource_indicators_supported": True,
                },
            )
        if url == "https://mcp.clickup.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.clickup.com",
                    "authorization_endpoint": "https://mcp.clickup.com/oauth/authorize",
                    "token_endpoint": "https://mcp.clickup.com/oauth/token",
                    "registration_endpoint": "https://mcp.clickup.com/oauth/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://mcp.clickup.com/oauth/register":
            payload = json.loads(request.content.decode())
            dcr_requests.append(payload)
            return httpx.Response(
                201,
                json={
                    "client_id": "clickup-dcr-client-1",
                    "token_endpoint_auth_method": "none",
                    "redirect_uris": payload["redirect_uris"],
                },
            )
        if url == "https://mcp.clickup.com/oauth/token":
            body = parse_qs(request.content.decode())
            assert body.get("resource") == ["https://mcp.clickup.com/mcp"]
            if body.get("grant_type") == ["authorization_code"]:
                assert body.get("code_verifier") == ["clickup-verifier-xyz"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "clickup-access-1",
                        "refresh_token": "clickup-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "read write",
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                assert body.get("refresh_token") == ["clickup-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "clickup-access-2",
                        "refresh_token": "clickup-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        if url == "https://api.clickup.com/api/v2/user":
            assert request.headers["authorization"] == "Bearer clickup-access-1"
            return httpx.Response(
                200,
                json={"user": {"id": 9012345, "email": "owner@example.test"}},
            )
        return httpx.Response(404)

    https_callback = core_callback("https://switch.example.test", "clickup")
    loopback_cb = loopback_redirect(39231)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dcr_client = RegisteredClient(
            service="clickup",
            name="ClickUp",
            session_factory=async_sessionmaker(),
            keyring=_keyring(),
            http=http,
            client_name="Switch (switch.example.test)",
            redirect_uris=[loopback_cb, https_callback],
            scopes=["read", "write"],
        )
        registered = await dcr_client._register(
            "https://mcp.clickup.com/oauth/register"
        )
        assert registered["client_id"] == "clickup-dcr-client-1"
        assert len(dcr_requests) == 1
        assert dcr_requests[0]["token_endpoint_auth_method"] == "none"
        assert dcr_requests[0]["redirect_uris"] == [loopback_cb, https_callback]

        adapter = OAuthAdapter(
            defn,
            StaticClient(
                OAuthClientCredentials(
                    registered["client_id"],
                    None,
                    authentication=None,
                    pinned_choices={},
                )
            ),
            http,
        )

        # Pick Read only at connect time over Core HTTPS callback
        read_url = await adapter.authorization_url(
            redirect_uri=https_callback,
            state="state-read",
            code_challenge="challenge-read",
            scopes=["read"],
            choices={},
        )
        read_qs = parse_qs(urlsplit(read_url).query)
        assert read_qs["client_id"] == ["clickup-dcr-client-1"]
        assert read_qs["redirect_uri"] == [https_callback]
        assert read_qs["code_challenge_method"] == ["S256"]
        assert read_qs["code_challenge"] == ["challenge-read"]
        assert read_qs["scope"] == ["read"]
        assert read_qs["resource"] == ["https://mcp.clickup.com/mcp"]

        # Pick Read and write at connect time over loopback callback
        write_url = await adapter.authorization_url(
            redirect_uri=loopback_cb,
            state="state-write",
            code_challenge="challenge-write",
            scopes=["read", "write"],
            choices={},
        )
        write_qs = parse_qs(urlsplit(write_url).query)
        assert write_qs["redirect_uri"] == [loopback_cb]
        assert write_qs["code_challenge_method"] == ["S256"]
        assert write_qs["scope"] == ["read write"]

        sign_in = await adapter.exchange_code(
            code="clickup-code-1",
            verifier="clickup-verifier-xyz",
            redirect_uri=https_callback,
            scopes=["read", "write"],
            choices={},
        )
        assert sign_in.client_id == "clickup-dcr-client-1"
        assert sign_in.granted_scopes == ["read", "write"]

        identity = await adapter.identify_sign_in(sign_in, {})
        assert identity.account_id == "9012345"
        assert identity.label == "owner@example.test"

        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "clickup-access-2"
        assert rotated.values["refresh_token"] == "clickup-refresh-2"

        # ClickUp advertises no revocation endpoint: disconnect surfaces remove_access.
        with pytest.raises(ConnectionNotRevocable, match="Settings → Apps"):
            await adapter.revoke_connection(rotated, "oauth")


async def test_clickup_discovery_refuses_redirects() -> None:
    defn = CATALOG["clickup"].definition

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        adapter = OAuthAdapter(
            defn,
            StaticClient(
                OAuthClientCredentials(
                    "clickup-dcr-client", None, authentication=None, pinned_choices={}
                )
            ),
            http,
        )
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})


async def test_clickup_ssrf_and_resource_origin_protection() -> None:
    defn = CATALOG["clickup"].definition

    def hostile_prm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.clickup.com/mcp":
            return httpx.Response(401)
        if url == "https://mcp.clickup.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://evil.example.test/mcp",
                    "authorization_servers": ["https://evil.example.test"],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(hostile_prm_handler)
    ) as http:
        adapter = OAuthAdapter(
            defn,
            StaticClient(
                OAuthClientCredentials(
                    "clickup-dcr-client", None, authentication=None, pinned_choices={}
                )
            ),
            http,
        )
        with pytest.raises(ServiceAdapterError, match="another server"):
            await adapter.endpoints({})

    policy = OutboundPolicy.parse("")
    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/oauth/token",
        "https://10.0.0.1/mcp",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(blocked, schemes=("https",))

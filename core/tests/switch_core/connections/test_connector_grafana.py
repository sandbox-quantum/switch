"""Layer 2 auth, path-suffixed discovery, DCR, MCP identity, classification, and disconnect tests for Grafana."""

from __future__ import annotations

import importlib.util
import json
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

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
from switch_core.connections.loader import CATALOG, SKILL_FORBIDDEN
from switch_core.connections.oauth_clients import (
    RegisteredClient,
    core_callback,
    loopback_redirect,
    redirect_uris,
)
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey
from switch_core.outbound import OutboundPolicy, OutboundURLRefused


def _broker(flag_on: bool) -> ServiceBroker:
    keyring = Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-grafana-test!"),),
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


def test_grafana_catalog_gating_pick_level_and_classification() -> None:
    entry = CATALOG["grafana"]
    defn = entry.definition
    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.adapter == "oauth"
    assert defn.publisher == "Grafana Labs"
    assert defn.links is not None
    assert (
        defn.links.documentation
        == "https://grafana.com/docs/grafana-cloud/ai-tools/mcp-servers/cloud-mcp/"
    )

    oauth = defn.auth.oauth
    assert oauth is not None
    assert oauth.registration == "dynamic"
    assert oauth.redirect == ["loopback", "core"]
    assert oauth.loopback_ports is None
    assert oauth.revocation_url is None
    assert oauth.revocation_discovered is False
    assert oauth.remove_access is not None
    assert "Revoke" in oauth.remove_access

    assert defn.auth.refresh == "rotating"
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 3600)

    assert defn.mcp is not None
    assert [(s.name, s.url) for s in defn.mcp.servers] == [
        ("grafana", "https://mcp.grafana.com/mcp")
    ]

    identity = defn.auth.identity
    assert identity is not None
    assert (identity.url, identity.mcp_tool) == (None, "user_info")
    assert identity.account_id == ["login", "currentOrgId"]
    assert identity.label == "email"

    # Connect-level ceiling picker separates Read vs Write scopes
    assert defn.pick_level_at_connect is True
    assert connect_levels(defn) == ["read", "write"]
    assert defn.access is not None
    assert defn.access.read is not None and defn.access.write is not None
    assert defn.access.read.scopes == ["grafana:read", "grafana:query"]
    assert defn.access.write.scopes == [
        "grafana:read",
        "grafana:query",
        "grafana:write",
    ]
    assert "grafana:write" not in defn.access.read.scopes

    # 3-tier classification with live-verified destructive and never overrides
    assert defn.tools is not None and defn.tools.mode == "classified"
    for tool_name in (
        "delete_annotation",
        "delete_snapshot",
        "delete_notebook",
        "alerting_rules_write",
        "alerting_routing_write",
        "alerting_silences_write",
        "create_datasource",
        "create_snapshot",
        "update_dashboard",
        "update_datasource",
        "publish_page_draft",
    ):
        assert (
            defn.classify_tool(tool_name, read_only_hint=True, destructive_hint=False)
            == "destructive"
        )
    for blocked_name in (
        "grafana_api_request",
        "run_gcx_command",
        "install_plugin",
    ):
        assert (
            defn.classify_tool(
                blocked_name, read_only_hint=True, destructive_hint=False
            )
            is None
        )
    assert (
        defn.classify_tool(
            "query_prometheus", read_only_hint=True, destructive_hint=False
        )
        == "read"
    )
    assert (
        defn.classify_tool(
            "create_folder", read_only_hint=False, destructive_hint=False
        )
        == "write"
    )
    assert (
        defn.classify_tool(
            "update_incident", read_only_hint=False, destructive_hint=True
        )
        == "destructive"
    )

    # Skill file shipped and passes credential hygiene rules
    skill = entry.skill_files["SKILL.md"]
    assert skill.startswith("---\nname: grafana\n")
    lower_skill = skill.lower()
    for forbidden in SKILL_FORBIDDEN:
        assert forbidden.lower() not in lower_skill

    # Experimental feature flag gating
    broker_off = _broker(False)
    assert broker_off.is_enabled("grafana") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("grafana")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("grafana") is True
    assert broker_on.is_experimental("grafana") is True


async def test_grafana_path_suffixed_discovery_dcr_pkce_identity_refresh_and_disconnect() -> (
    None
):
    defn = CATALOG["grafana"].definition
    assert defn.auth.oauth is not None
    assert defn.access is not None and defn.access.write is not None
    assert defn.access.read is not None

    dcr_requests: list[dict[str, object]] = []
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        # Unauthenticated initialize probe -> 401 without resource_metadata header
        # triggers RFC 9728 path-suffixed PRM fallback.
        if url == "https://mcp.grafana.com/mcp" and request.method == "POST":
            return httpx.Response(401)
        if url == "https://mcp.grafana.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.grafana.com/mcp",
                    "authorization_servers": ["https://mcp.grafana.com/mcp"],
                    "scopes_supported": [
                        "grafana:read",
                        "grafana:query",
                        "grafana:write",
                    ],
                },
            )
        if url == "https://mcp.grafana.com/.well-known/oauth-authorization-server/mcp":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.grafana.com/mcp",
                    "authorization_endpoint": "https://mcp.grafana.com/mcp/oauth/authorize",
                    "token_endpoint": "https://mcp.grafana.com/mcp/oauth/token",
                    "registration_endpoint": "https://mcp.grafana.com/mcp/oauth/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://mcp.grafana.com/mcp/oauth/register":
            body = json.loads(request.content.decode())
            dcr_requests.append(body)
            return httpx.Response(
                201,
                json={
                    "client_id": "eyJhbGciOiJFUzI1NiJ9.grafana-dcr-payload.sig",
                    "token_endpoint_auth_method": "none",
                    "redirect_uris": body["redirect_uris"],
                },
            )
        if url == "https://mcp.grafana.com/mcp/oauth/token":
            form = parse_qs(request.content.decode())
            assert form.get("resource") == ["https://mcp.grafana.com/mcp"]
            if form.get("grant_type") == ["authorization_code"]:
                assert form.get("code_verifier") == ["grafana-verifier"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "grafana-access-1",
                        "refresh_token": "grafana-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "grafana:read grafana:query grafana:write",
                    },
                )
            if form.get("grant_type") == ["refresh_token"]:
                assert form.get("refresh_token") == ["grafana-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "grafana-access-2",
                        "refresh_token": "grafana-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        return httpx.Response(404)

    public_url = "https://switch.example.test"
    expected_redirects = redirect_uris(
        "grafana",
        defn.auth.oauth.redirect,
        public_url,
        defn.auth.oauth.loopback_ports,
    )
    assert expected_redirects == [
        "http://127.0.0.1/switch-services/callback",
        core_callback(public_url, "grafana"),
    ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dcr = RegisteredClient(
            service="grafana",
            name="Grafana",
            session_factory=None,  # type: ignore[arg-type]
            keyring=Keyring(
                keys=(MasterKey("k1", b"test-secret-key-for-grafana-test!"),),
                legacy_secret=None,
            ),
            http=http,
            client_name="Switch (switch.example.test)",
            redirect_uris=expected_redirects,
            scopes=defn.access.write.scopes or [],
        )
        client_creds = StaticClient(
            OAuthClientCredentials(
                "eyJhbGciOiJFUzI1NiJ9.grafana-dcr-payload.sig",
                None,
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client_creds, http)

        endpoints = await adapter.endpoints({})
        assert endpoints.authorization == "https://mcp.grafana.com/mcp/oauth/authorize"
        assert endpoints.token == "https://mcp.grafana.com/mcp/oauth/token"
        assert endpoints.registration == "https://mcp.grafana.com/mcp/oauth/register"
        assert endpoints.revocation is None
        assert endpoints.resource == "https://mcp.grafana.com/mcp"
        assert (
            "https://mcp.grafana.com/.well-known/oauth-protected-resource/mcp"
            in seen_urls
        )
        assert (
            "https://mcp.grafana.com/.well-known/oauth-authorization-server/mcp"
            in seen_urls
        )

        # Verify DCR registers both loopback and HTTPS Core callbacks as public PKCE client
        registered = await dcr._register(endpoints.registration)
        assert registered["client_id"].startswith("eyJhbGciOiJFUzI1NiJ9.")
        assert len(dcr_requests) == 1
        assert dcr_requests[0]["token_endpoint_auth_method"] == "none"
        assert dcr_requests[0]["redirect_uris"] == expected_redirects
        assert dcr_requests[0]["scope"] == "grafana:read grafana:query grafana:write"

        # Loopback authorization URL with Read ceiling scopes
        read_url = await adapter.authorization_url(
            redirect_uri=loopback_redirect(39231),
            state="grafana-state-read",
            code_challenge="grafana-challenge-read",
            scopes=defn.access.read.scopes or [],
            choices={},
        )
        read_qs = parse_qs(urlsplit(read_url).query)
        assert read_qs["code_challenge_method"] == ["S256"]
        assert read_qs["code_challenge"] == ["grafana-challenge-read"]
        assert read_qs["state"] == ["grafana-state-read"]
        assert read_qs["scope"] == ["grafana:read grafana:query"]
        assert read_qs["resource"] == ["https://mcp.grafana.com/mcp"]
        assert read_qs["redirect_uri"] == [loopback_redirect(39231)]

        # Core HTTPS authorization URL with Write ceiling scopes
        https_cb = core_callback(public_url, "grafana")
        write_url = await adapter.authorization_url(
            redirect_uri=https_cb,
            state="grafana-state-write",
            code_challenge="grafana-challenge-write",
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        write_qs = parse_qs(urlsplit(write_url).query)
        assert write_qs["scope"] == ["grafana:read grafana:query grafana:write"]
        assert write_qs["redirect_uri"] == [https_cb]

        # Code exchange with PKCE verifier
        sign_in = await adapter.exchange_code(
            code="grafana-code-1",
            verifier="grafana-verifier",
            redirect_uri=https_cb,
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        assert sign_in.granted_scopes == [
            "grafana:read",
            "grafana:query",
            "grafana:write",
        ]

        # MCP identity refuses unguarded HTTP clients (outbound SSRF policy enforced)
        with pytest.raises(ServiceAdapterError, match="outbound policy"):
            await adapter.identify_sign_in(sign_in, {})

        # Composite account_id [login, currentOrgId] & email label from user_info
        identity = adapter._identity_of(
            {
                "login": "oncall-sre",
                "currentOrgId": 42,
                "email": "sre@example.test",
            }
        )
        assert identity.account_id == "oncall-sre:42"
        assert identity.label == "sre@example.test"

        # Separator escaping prevents cross-account aliasing
        escaped = adapter._identity_of(
            {
                "login": "a:b",
                "currentOrgId": 1,
                "email": "ab@example.test",
            }
        )
        assert escaped.account_id == "a%3Ab:1"

        # Rotating refresh token exchange
        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "grafana-access-2"
        assert rotated.values["refresh_token"] == "grafana-refresh-2"

        # Clean disconnect without RFC 7009 endpoint surfaces remove_access instructions
        with pytest.raises(ConnectionNotRevocable) as exc:
            await adapter.revoke_connection(rotated, "oauth")
        assert defn.auth.oauth.remove_access is not None
        assert str(exc.value) == defn.auth.oauth.remove_access


async def test_grafana_discovery_refuses_redirects_bad_pkce_and_ssrf() -> None:
    defn = CATALOG["grafana"].definition
    client = StaticClient(
        OAuthClientCredentials(
            "grafana-client", None, authentication=None, pinned_choices={}
        )
    )

    # 1. Refuses HTTP redirects (metadata IP SSRF)
    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

    # 2. Refuses authorization server without PKCE S256
    def no_s256_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.grafana.com/mcp":
            return httpx.Response(401)
        if url == "https://mcp.grafana.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.grafana.com/mcp",
                    "authorization_servers": ["https://mcp.grafana.com/mcp"],
                },
            )
        if url == "https://mcp.grafana.com/.well-known/oauth-authorization-server/mcp":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.grafana.com/mcp",
                    "authorization_endpoint": "https://mcp.grafana.com/mcp/oauth/authorize",
                    "token_endpoint": "https://mcp.grafana.com/mcp/oauth/token",
                    "code_challenge_methods_supported": ["plain"],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(no_s256_handler)
    ) as http:
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError, match="S256"):
            await adapter.endpoints({})

    # 3. Outbound SSRF policy rejects loopback and cloud metadata targets
    policy = OutboundPolicy.parse("")
    for forbidden_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/mcp",
        "https://10.0.0.1/mcp",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(forbidden_url, schemes=("https",))


async def test_grafana_drift_probe_supports_path_suffixed_discovery() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    probe_path = repo_root / "scripts" / "connector_drift_probe.py"
    spec = importlib.util.spec_from_file_location("connector_drift_probe", probe_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class _AllowAllPolicy:
        async def check_url(self, url: str, *, schemes: tuple[str, ...] = ()) -> None:
            assert url.startswith("https://")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.grafana.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.grafana.com/mcp",
                    "authorization_servers": ["https://mcp.grafana.com/mcp"],
                },
            )
        if url == "https://mcp.grafana.com/.well-known/oauth-authorization-server/mcp":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.grafana.com/mcp",
                    "authorization_endpoint": "https://mcp.grafana.com/mcp/oauth/authorize",
                    "token_endpoint": "https://mcp.grafana.com/mcp/oauth/token",
                    "registration_endpoint": "https://mcp.grafana.com/mcp/oauth/register",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await module.probe_oauth_discovery(
            http,
            _AllowAllPolicy(),
            "grafana",
            "https://mcp.grafana.com/mcp",
        )
    assert res["status"] == "ok"
    assert res["prm_status"] == 200
    assert res["asm_status"] == 200
    assert res["authorization_server"] == "https://mcp.grafana.com/mcp"
    assert res["has_registration_endpoint"] is True
    assert res["has_revocation_endpoint"] is False
    assert res["warnings"] == []
    assert res["errors"] == []

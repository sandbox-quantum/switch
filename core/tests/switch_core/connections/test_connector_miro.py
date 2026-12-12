"""Layer 2 auth, trailing-slash discovery, DCR, MCP identity, classification, and disconnect tests for Miro."""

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
from switch_core.feature_flags import BETA_CONNECTORS
from switch_core.keys import Keyring, MasterKey
from switch_core.outbound import OutboundPolicy, OutboundURLRefused


def _broker(flag_on: bool) -> ServiceBroker:
    keyring = Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-miro-tests!!"),),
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


def test_miro_catalog_gating_pick_level_and_classification() -> None:
    entry = CATALOG["miro"]
    defn = entry.definition
    assert defn.enabled is True
    assert defn.feature_flag == BETA_CONNECTORS
    assert defn.adapter == "oauth"
    assert defn.category == "Design"
    assert defn.publisher == "Miro"
    assert defn.links is not None
    assert defn.links.documentation == "https://developers.miro.com/docs/miro-mcp"
    assert defn.links.support == "https://help.miro.com"
    assert defn.links.privacy == "https://miro.com/legal/privacy-policy/"

    oauth = defn.auth.oauth
    assert oauth is not None
    assert oauth.registration == "dynamic"
    assert oauth.redirect == ["loopback", "core"]
    assert oauth.loopback_ports == [39231, 39232, 39233, 39234, 39235]
    assert oauth.revocation_url is None
    assert oauth.revocation_discovered is False
    assert oauth.remove_access is not None
    assert "Apps & Integrations" in oauth.remove_access

    assert defn.auth.refresh == "rotating"
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 3600)

    assert defn.mcp is not None
    assert [(s.name, s.url) for s in defn.mcp.servers] == [
        ("miro", "https://mcp.miro.com/")
    ]

    identity = defn.auth.identity
    assert identity is not None
    assert (identity.url, identity.mcp_tool) == (None, "user_who_am_i")
    assert identity.account_id == ["team_id", "user_id"]
    assert identity.label == "user_id"

    # Miro's MCP proxy always grants boards:write even when only boards:read is
    # requested; sign-in uses the full bundle and per-agent grants enforce tiers.
    assert defn.pick_level_at_connect is False
    assert connect_levels(defn) == ["write"]
    assert defn.access is not None
    assert defn.access.read is not None and defn.access.write is not None
    expected_scopes = [
        "boards:read",
        "boards:write",
        "openid",
        "email",
    ]
    assert defn.access.read.scopes == expected_scopes
    assert defn.access.write.scopes == expected_scopes

    # 3-tier classification with live-verified overrides
    assert defn.tools is not None and defn.tools.mode == "classified"
    for upload_tool in ("image_get_upload_url", "canvas_get_html_upload_url"):
        assert (
            defn.classify_tool(upload_tool, read_only_hint=True, destructive_hint=False)
            == "write"
        )
    for tool_name in (
        "board_share",
        "board_role_update",
        "space_share",
        "space_role_update",
        "board_move_to_team",
        "section_delete",
        "canvas_update_from_svg",
    ):
        assert (
            defn.classify_tool(tool_name, read_only_hint=True, destructive_hint=False)
            == "destructive"
        )
    assert (
        defn.classify_tool(
            "content_search", read_only_hint=True, destructive_hint=False
        )
        == "read"
    )
    assert (
        defn.classify_tool("board_create", read_only_hint=False, destructive_hint=False)
        == "write"
    )
    assert (
        defn.classify_tool("board_delete", read_only_hint=False, destructive_hint=True)
        == "destructive"
    )

    # Skill file shipped and passes credential hygiene rules
    skill = entry.skill_files["SKILL.md"]
    assert skill.startswith("---\nname: miro\n")
    lower_skill = skill.lower()
    for forbidden in SKILL_FORBIDDEN:
        assert forbidden.lower() not in lower_skill

    # Beta feature flag gating
    broker_off = _broker(False)
    assert broker_off.is_enabled("miro") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("miro")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("miro") is True
    assert broker_on.is_beta("miro") is True


async def test_miro_trailing_slash_discovery_dcr_pkce_identity_refresh_and_disconnect() -> (
    None
):
    defn = CATALOG["miro"].definition
    assert defn.auth.oauth is not None
    assert defn.access is not None and defn.access.write is not None
    assert defn.access.read is not None

    dcr_requests: list[dict[str, object]] = []
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        # Unauthenticated initialize probe -> 401 triggers RFC 9728 PRM fallback
        if url == "https://mcp.miro.com/" and request.method == "POST":
            return httpx.Response(401)
        if url == "https://mcp.miro.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.miro.com/",
                    "authorization_servers": ["https://mcp.miro.com/"],
                    "scopes_supported": [
                        "boards:read",
                        "boards:write",
                        "openid",
                        "email",
                    ],
                },
            )
        if url == "https://mcp.miro.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.miro.com/",
                    "authorization_endpoint": "https://mcp.miro.com/authorize",
                    "token_endpoint": "https://mcp.miro.com/token",
                    "registration_endpoint": "https://mcp.miro.com/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "revocation_endpoint": None,
                    "introspection_endpoint": None,
                    "userinfo_endpoint": None,
                },
            )
        if url == "https://mcp.miro.com/register":
            body = json.loads(request.content.decode())
            dcr_requests.append(body)
            return httpx.Response(
                201,
                json={
                    "client_id": "miro-dcr-client-1",
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "redirect_uris": body["redirect_uris"],
                },
            )
        if url == "https://mcp.miro.com/token":
            form = parse_qs(request.content.decode())
            assert form.get("resource") == ["https://mcp.miro.com/"]
            if form.get("grant_type") == ["authorization_code"]:
                assert form.get("code_verifier") == ["miro-verifier"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "miro-access-1",
                        "refresh_token": "miro-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "boards:read boards:write openid email",
                    },
                )
            if form.get("grant_type") == ["refresh_token"]:
                assert form.get("refresh_token") == ["miro-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "miro-access-2",
                        "refresh_token": "miro-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        return httpx.Response(404)

    public_url = "https://switch.example.test"
    expected_redirects = redirect_uris(
        "miro",
        defn.auth.oauth.redirect,
        public_url,
        defn.auth.oauth.loopback_ports,
    )
    assert expected_redirects == [
        *(loopback_redirect(p) for p in [39231, 39232, 39233, 39234, 39235]),
        core_callback(public_url, "miro"),
    ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dcr = RegisteredClient(
            service="miro",
            name="Miro",
            session_factory=None,  # type: ignore[arg-type]
            keyring=Keyring(
                keys=(MasterKey("k1", b"test-secret-key-for-miro-tests!!"),),
                legacy_secret=None,
            ),
            http=http,
            client_name="Switch (switch.example.test)",
            redirect_uris=expected_redirects,
            scopes=defn.access.write.scopes or [],
        )
        client_creds = StaticClient(
            OAuthClientCredentials(
                "miro-dcr-client-1",
                None,
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client_creds, http)

        endpoints = await adapter.endpoints({})
        assert endpoints.authorization == "https://mcp.miro.com/authorize"
        assert endpoints.token == "https://mcp.miro.com/token"
        assert endpoints.registration == "https://mcp.miro.com/register"
        assert endpoints.revocation is None
        assert endpoints.introspection is None
        assert endpoints.resource == "https://mcp.miro.com/"
        assert "https://mcp.miro.com/.well-known/oauth-protected-resource" in seen_urls
        assert (
            "https://mcp.miro.com/.well-known/oauth-authorization-server" in seen_urls
        )

        # Verify DCR registers both loopback and HTTPS Core callbacks as public PKCE client
        registered = await dcr._register(endpoints.registration)
        assert registered["client_id"] == "miro-dcr-client-1"
        assert len(dcr_requests) == 1
        assert dcr_requests[0]["token_endpoint_auth_method"] == "none"
        assert dcr_requests[0]["redirect_uris"] == expected_redirects
        assert dcr_requests[0]["scope"] == "boards:read boards:write openid email"

        # Loopback authorization URL with Miro MCP scopes
        read_url = await adapter.authorization_url(
            redirect_uri=loopback_redirect(39231),
            state="miro-state-read",
            code_challenge="miro-challenge-read",
            scopes=defn.access.read.scopes or [],
            choices={},
        )
        read_qs = parse_qs(urlsplit(read_url).query)
        assert read_qs["code_challenge_method"] == ["S256"]
        assert read_qs["code_challenge"] == ["miro-challenge-read"]
        assert read_qs["state"] == ["miro-state-read"]
        assert read_qs["scope"] == ["boards:read boards:write openid email"]
        assert read_qs["resource"] == ["https://mcp.miro.com/"]
        assert read_qs["redirect_uri"] == [loopback_redirect(39231)]

        # Core HTTPS authorization URL with Write ceiling scopes
        https_cb = core_callback(public_url, "miro")
        write_url = await adapter.authorization_url(
            redirect_uri=https_cb,
            state="miro-state-write",
            code_challenge="miro-challenge-write",
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        write_qs = parse_qs(urlsplit(write_url).query)
        assert write_qs["scope"] == ["boards:read boards:write openid email"]
        assert write_qs["redirect_uri"] == [https_cb]

        # Code exchange with PKCE verifier
        sign_in = await adapter.exchange_code(
            code="miro-code-1",
            verifier="miro-verifier",
            redirect_uri=https_cb,
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        assert sign_in.granted_scopes == [
            "boards:read",
            "boards:write",
            "openid",
            "email",
        ]

        # MCP identity refuses unguarded HTTP clients (outbound SSRF policy enforced)
        with pytest.raises(ServiceAdapterError, match="outbound policy"):
            await adapter.identify_sign_in(sign_in, {})

        # Account identity extraction from live-verified user_who_am_i shape
        identity = adapter._identity_of(
            {
                "org_id": "3458764500000000099",
                "team_id": "3458764500000000002",
                "user_id": "3458764500000000001",
                "workspace_id": "3458764500000000002",
            }
        )
        assert identity.account_id == "3458764500000000002:3458764500000000001"
        assert identity.label == "3458764500000000001"

        # Rotating refresh token exchange
        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "miro-access-2"
        assert rotated.values["refresh_token"] == "miro-refresh-2"

        # Clean disconnect without RFC 7009 endpoint surfaces remove_access instructions
        with pytest.raises(ConnectionNotRevocable) as exc:
            await adapter.revoke_connection(rotated, "oauth")
        assert defn.auth.oauth.remove_access is not None
        assert str(exc.value) == defn.auth.oauth.remove_access


async def test_miro_discovery_refuses_redirects_bad_pkce_and_ssrf() -> None:
    defn = CATALOG["miro"].definition
    client = StaticClient(
        OAuthClientCredentials(
            "miro-client", None, authentication=None, pinned_choices={}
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
        if url == "https://mcp.miro.com/":
            return httpx.Response(401)
        if url == "https://mcp.miro.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.miro.com/",
                    "authorization_servers": ["https://mcp.miro.com/"],
                },
            )
        if url == "https://mcp.miro.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.miro.com/",
                    "authorization_endpoint": "https://mcp.miro.com/authorize",
                    "token_endpoint": "https://mcp.miro.com/token",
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
        "https://127.0.0.1/",
        "https://10.0.0.1/",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(forbidden_url, schemes=("https",))


async def test_miro_drift_probe_supports_trailing_slash_discovery() -> None:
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
        if url == "https://mcp.miro.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.miro.com/",
                    "authorization_servers": ["https://mcp.miro.com/"],
                },
            )
        if url == "https://mcp.miro.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.miro.com/",
                    "authorization_endpoint": "https://mcp.miro.com/authorize",
                    "token_endpoint": "https://mcp.miro.com/token",
                    "registration_endpoint": "https://mcp.miro.com/register",
                    "code_challenge_methods_supported": ["S256"],
                    "revocation_endpoint": None,
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await module.probe_oauth_discovery(
            http,
            _AllowAllPolicy(),
            "miro",
            "https://mcp.miro.com/",
        )
    assert res["status"] == "ok"
    assert res["prm_status"] == 200
    assert res["asm_status"] == 200
    assert res["authorization_server"] == "https://mcp.miro.com"
    assert res["has_registration_endpoint"] is True
    assert res["has_revocation_endpoint"] is False
    assert res["warnings"] == []
    assert res["errors"] == []

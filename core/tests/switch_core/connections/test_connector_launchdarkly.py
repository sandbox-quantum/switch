"""Layer 2 auth, path-suffixed discovery, DCR, read_url, identity, refresh, disconnect, and SSRF tests for LaunchDarkly."""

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
from switch_core.connections.broker import ServiceBroker, ServiceError, _server_url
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
        keys=(MasterKey("k1", b"test-secret-key-for-ld-tests!!!!"),),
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


def test_launchdarkly_catalog_gating_read_url_pick_level_and_classification() -> None:
    entry = CATALOG["launchdarkly"]
    defn = entry.definition
    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.adapter == "oauth"
    assert defn.category == "Deployment"
    assert defn.publisher == "LaunchDarkly"
    assert defn.links is not None
    assert (
        defn.links.documentation
        == "https://launchdarkly.com/docs/home/launchdarkly-mcp/hosted"
    )
    assert defn.links.support == "https://support.launchdarkly.com"
    assert defn.links.privacy == "https://launchdarkly.com/policies/privacy"

    oauth = defn.auth.oauth
    assert oauth is not None
    assert oauth.registration == "dynamic"
    assert oauth.redirect == ["loopback", "core"]
    assert oauth.loopback_ports == [39231, 39232, 39233, 39234, 39235]
    assert oauth.revocation_url is None
    assert oauth.revocation_discovered is False
    assert oauth.remove_access is not None
    assert "Authorization" in oauth.remove_access

    assert defn.auth.refresh == "rotating"
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 7200)

    # Server-side read-only mode via `?writes=none`
    assert defn.mcp is not None
    assert len(defn.mcp.servers) == 1
    server = defn.mcp.servers[0]
    assert server.name == "launchdarkly"
    assert server.url == "https://mcp.launchdarkly.com/mcp"
    assert server.read_url == "https://mcp.launchdarkly.com/mcp?writes=none"
    assert server.url_for("read") == "https://mcp.launchdarkly.com/mcp?writes=none"
    assert server.url_for("write") == "https://mcp.launchdarkly.com/mcp"
    assert (
        _server_url(entry, server, "read", {})
        == "https://mcp.launchdarkly.com/mcp?writes=none"
    )
    assert _server_url(entry, server, "write", {}) == "https://mcp.launchdarkly.com/mcp"

    identity = defn.auth.identity
    assert identity is not None
    assert identity.url == "https://app.launchdarkly.com/api/v2/caller-identity"
    assert identity.mcp_tool is None
    assert identity.account_id == ["accountId", "memberId"]
    assert identity.label == "memberId"

    # Connect-level ceiling picker separates Read vs Write scopes
    assert defn.pick_level_at_connect is True
    assert connect_levels(defn) == ["read", "write"]
    assert defn.access is not None
    assert defn.access.read is not None and defn.access.write is not None
    assert defn.access.read.scopes == ["reader", "observability", "offline_access"]
    assert defn.access.write.scopes == [
        "reader",
        "writer",
        "observability",
        "offline_access",
    ]
    assert "writer" not in defn.access.read.scopes

    # 3-tier classification with live-verified destructive and never overrides
    assert defn.tools is not None and defn.tools.mode == "classified"
    for tool_name in (
        "start-guarded-rollout",
        "toggle-flag",
        "delete-flag",
        "archive-flag",
        "update-flag-targeting",
        "delete-segment",
        "delete-agent-config",
    ):
        assert (
            defn.classify_tool(tool_name, read_only_hint=True, destructive_hint=False)
            == "destructive"
        )
    # Vendor marks `get-sdk-key` and `invite-members` readOnlyHint: true;
    # Switch hard-blocks both (`never`) for credential and IAM safety.
    for blocked_name in ("get-sdk-key", "invite-members"):
        assert (
            defn.classify_tool(
                blocked_name, read_only_hint=True, destructive_hint=False
            )
            is None
        )
    assert (
        defn.classify_tool("get-flags", read_only_hint=True, destructive_hint=False)
        == "read"
    )
    assert (
        defn.classify_tool("create-flag", read_only_hint=False, destructive_hint=False)
        == "write"
    )
    assert (
        defn.classify_tool(
            "stop-experiment-iteration", read_only_hint=False, destructive_hint=True
        )
        == "destructive"
    )
    # Unlabeled tools safely default to write
    assert (
        defn.classify_tool("unlabeled_tool", read_only_hint=None, destructive_hint=None)
        == "write"
    )

    # Skill file shipped and passes credential hygiene rules
    skill = entry.skill_files["SKILL.md"]
    assert skill.startswith("---\nname: launchdarkly\n")
    lower_skill = skill.lower()
    for forbidden in SKILL_FORBIDDEN:
        assert forbidden.lower() not in lower_skill

    # Experimental feature flag gating
    broker_off = _broker(False)
    assert broker_off.is_enabled("launchdarkly") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("launchdarkly")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("launchdarkly") is True
    assert broker_on.is_experimental("launchdarkly") is True


async def test_launchdarkly_discovery_dcr_pkce_identity_refresh_and_disconnect() -> (
    None
):
    defn = CATALOG["launchdarkly"].definition
    assert defn.auth.oauth is not None
    assert defn.access is not None and defn.access.write is not None
    assert defn.access.read is not None

    dcr_requests: list[dict[str, object]] = []
    seen_urls: list[str] = []
    revoked_calls: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        # Unauthenticated initialize probe -> 401 without resource_metadata header
        # triggers RFC 9728 path-suffixed PRM fallback.
        if url == "https://mcp.launchdarkly.com/mcp" and request.method == "POST":
            return httpx.Response(401)
        if (
            url
            == "https://mcp.launchdarkly.com/.well-known/oauth-protected-resource/mcp"
        ):
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.launchdarkly.com/mcp",
                    "authorization_servers": ["https://app.launchdarkly.com"],
                    "scopes_supported": [
                        "reader",
                        "writer",
                        "observability",
                        "offline_access",
                    ],
                },
            )
        if url == "https://app.launchdarkly.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://app.launchdarkly.com",
                    "authorization_endpoint": "https://app.launchdarkly.com/trust/oauth/authorize",
                    "token_endpoint": "https://app.launchdarkly.com/trust/oauth/token",
                    "revocation_endpoint": "https://app.launchdarkly.com/trust/oauth/revoke",
                    "registration_endpoint": "https://app.launchdarkly.com/trust/oauth/register/dcr",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://app.launchdarkly.com/trust/oauth/register/dcr":
            body = json.loads(request.content.decode())
            dcr_requests.append(body)
            return httpx.Response(
                201,
                json={
                    "client_id": "ld-dcr-client-id-123",
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "redirect_uris": body["redirect_uris"],
                },
            )
        if url == "https://app.launchdarkly.com/trust/oauth/token":
            form = parse_qs(request.content.decode())
            assert form.get("resource") == ["https://mcp.launchdarkly.com/mcp"]
            if form.get("grant_type") == ["authorization_code"]:
                assert form.get("code_verifier") == ["ld-verifier"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "ld-access-1",
                        "refresh_token": "ld-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 7200,
                        "scope": "reader writer observability offline_access",
                    },
                )
            if form.get("grant_type") == ["refresh_token"]:
                assert form.get("refresh_token") == ["ld-refresh-1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "ld-access-2",
                        "refresh_token": "ld-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 7200,
                    },
                )
        if url == "https://app.launchdarkly.com/api/v2/caller-identity":
            assert request.headers["authorization"] == "Bearer ld-access-1"
            return httpx.Response(
                200,
                json={
                    "accountId": "000000000000000000000001",
                    "memberId": "000000000000000000000002",
                    "authKind": "oauth",
                    "serviceToken": False,
                },
            )
        if url == "https://app.launchdarkly.com/trust/oauth/revoke":
            revoked_calls.append(parse_qs(request.content.decode()))
            return httpx.Response(
                401,
                json={
                    "code": "unauthorized",
                    "message": "Invalid account ID header",
                },
            )
        return httpx.Response(404)

    public_url = "https://switch.example.test"
    expected_redirects = redirect_uris(
        "launchdarkly",
        defn.auth.oauth.redirect,
        public_url,
        defn.auth.oauth.loopback_ports,
    )
    assert expected_redirects == [
        *(loopback_redirect(p) for p in [39231, 39232, 39233, 39234, 39235]),
        core_callback(public_url, "launchdarkly"),
    ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dcr = RegisteredClient(
            service="launchdarkly",
            name="LaunchDarkly",
            session_factory=None,  # type: ignore[arg-type]
            keyring=Keyring(
                keys=(MasterKey("k1", b"test-secret-key-for-ld-tests!!!!"),),
                legacy_secret=None,
            ),
            http=http,
            client_name="Switch (switch.example.test)",
            redirect_uris=expected_redirects,
            scopes=defn.access.write.scopes or [],
        )
        client_creds = StaticClient(
            OAuthClientCredentials(
                "ld-dcr-client-id-123",
                None,
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client_creds, http)

        endpoints = await adapter.endpoints({})
        assert (
            endpoints.authorization
            == "https://app.launchdarkly.com/trust/oauth/authorize"
        )
        assert endpoints.token == "https://app.launchdarkly.com/trust/oauth/token"
        assert (
            endpoints.registration
            == "https://app.launchdarkly.com/trust/oauth/register/dcr"
        )
        assert endpoints.revocation == "https://app.launchdarkly.com/trust/oauth/revoke"
        assert endpoints.resource == "https://mcp.launchdarkly.com/mcp"
        assert (
            "https://mcp.launchdarkly.com/.well-known/oauth-protected-resource/mcp"
            in seen_urls
        )
        assert (
            "https://app.launchdarkly.com/.well-known/oauth-authorization-server"
            in seen_urls
        )

        # Verify DCR registers both loopback and HTTPS Core callbacks as public PKCE client
        registered = await dcr._register(endpoints.registration)
        assert registered["client_id"] == "ld-dcr-client-id-123"
        assert len(dcr_requests) == 1
        assert dcr_requests[0]["token_endpoint_auth_method"] == "none"
        assert dcr_requests[0]["redirect_uris"] == expected_redirects
        assert dcr_requests[0]["scope"] == "reader writer observability offline_access"

        # Loopback authorization URL with Read ceiling scopes (excludes `writer`)
        read_auth_url = await adapter.authorization_url(
            redirect_uri=loopback_redirect(39231),
            state="ld-state-read",
            code_challenge="ld-challenge-read",
            scopes=defn.access.read.scopes or [],
            choices={},
        )
        read_qs = parse_qs(urlsplit(read_auth_url).query)
        assert read_qs["code_challenge_method"] == ["S256"]
        assert read_qs["code_challenge"] == ["ld-challenge-read"]
        assert read_qs["state"] == ["ld-state-read"]
        assert read_qs["scope"] == ["reader observability offline_access"]
        assert read_qs["resource"] == ["https://mcp.launchdarkly.com/mcp"]
        assert read_qs["redirect_uri"] == [loopback_redirect(39231)]

        # Core HTTPS authorization URL with Write ceiling scopes
        https_cb = core_callback(public_url, "launchdarkly")
        write_auth_url = await adapter.authorization_url(
            redirect_uri=https_cb,
            state="ld-state-write",
            code_challenge="ld-challenge-write",
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        write_qs = parse_qs(urlsplit(write_auth_url).query)
        assert write_qs["scope"] == ["reader writer observability offline_access"]
        assert write_qs["redirect_uri"] == [https_cb]

        # Code exchange with PKCE verifier
        sign_in = await adapter.exchange_code(
            code="ld-code-1",
            verifier="ld-verifier",
            redirect_uri=https_cb,
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        assert sign_in.granted_scopes == [
            "reader",
            "writer",
            "observability",
            "offline_access",
        ]

        # Identity probe against `/api/v2/caller-identity`
        identity = await adapter.identify_sign_in(sign_in, {})
        assert (
            identity.account_id
            == "000000000000000000000001:000000000000000000000002"
        )
        assert identity.label == "000000000000000000000002"

        # Rotating refresh token exchange
        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "ld-access-2"
        assert rotated.values["refresh_token"] == "ld-refresh-2"

        # Clean disconnect surfaces remove_access (public DCR clients get 401 on /trust/oauth/revoke)
        with pytest.raises(ConnectionNotRevocable) as exc:
            await adapter.revoke_connection(rotated, "oauth")
        assert defn.auth.oauth.remove_access is not None
        assert str(exc.value) == defn.auth.oauth.remove_access
        assert revoked_calls == []


async def test_launchdarkly_discovery_refuses_redirects_bad_pkce_and_ssrf() -> None:
    defn = CATALOG["launchdarkly"].definition
    client = StaticClient(
        OAuthClientCredentials(
            "ld-client", None, authentication=None, pinned_choices={}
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
        if url == "https://mcp.launchdarkly.com/mcp":
            return httpx.Response(401)
        if (
            url
            == "https://mcp.launchdarkly.com/.well-known/oauth-protected-resource/mcp"
        ):
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.launchdarkly.com/mcp",
                    "authorization_servers": ["https://app.launchdarkly.com"],
                },
            )
        if url == "https://app.launchdarkly.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://app.launchdarkly.com",
                    "authorization_endpoint": "https://app.launchdarkly.com/trust/oauth/authorize",
                    "token_endpoint": "https://app.launchdarkly.com/trust/oauth/token",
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

    # 3. Outbound SSRF policy rejects loopback, private, and cloud metadata targets
    policy = OutboundPolicy.parse("")
    for forbidden_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/mcp",
        "https://10.0.0.1/mcp",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(forbidden_url, schemes=("https",))


async def test_launchdarkly_drift_probe_supports_path_suffixed_prm_and_revocation() -> (
    None
):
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
        if (
            url
            == "https://mcp.launchdarkly.com/.well-known/oauth-protected-resource/mcp"
        ):
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.launchdarkly.com/mcp",
                    "authorization_servers": ["https://app.launchdarkly.com"],
                },
            )
        if url == "https://app.launchdarkly.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://app.launchdarkly.com",
                    "authorization_endpoint": "https://app.launchdarkly.com/trust/oauth/authorize",
                    "token_endpoint": "https://app.launchdarkly.com/trust/oauth/token",
                    "revocation_endpoint": "https://app.launchdarkly.com/trust/oauth/revoke",
                    "registration_endpoint": "https://app.launchdarkly.com/trust/oauth/register/dcr",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await module.probe_oauth_discovery(
            http,
            _AllowAllPolicy(),
            "launchdarkly",
            "https://mcp.launchdarkly.com/mcp",
        )
    assert res["status"] == "ok"
    assert res["prm_status"] == 200
    assert res["asm_status"] == 200
    assert res["authorization_server"] == "https://app.launchdarkly.com"
    assert res["has_registration_endpoint"] is True
    assert res["has_revocation_endpoint"] is True
    assert res["warnings"] == []
    assert res["errors"] == []

"""Layer 2 auth, discovery, DCR, PKCE, state replay, MCP identity, refresh, disconnect, and SSRF tests for Calendly."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from switch_core.connections.adapters import (
    ConnectionNotRevocable,
    ConnectionSecret,
    ReauthorizationRequiredError,
    ServiceAdapterError,
)
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.broker import (
    ServiceBroker,
    ServiceError,
)
from switch_core.connections.broker import (
    SignIn as BrokerSignIn,
)
from switch_core.connections.flows import (
    FlowError,
    ServiceFlow,
    ServiceFlows,
    connect_levels,
)
from switch_core.connections.loader import CATALOG, SKILL_FORBIDDEN, OAuthClient
from switch_core.connections.oauth_clients import (
    RegisteredClient,
    client_name,
    core_callback,
    loopback_redirect,
    redirect_uris,
)
from switch_core.connections.registry import (
    ClientRegistration,
    ServiceSetupError,
    build_adapters,
)
from switch_core.connections.sign_in_flows import SignInFlows, StoredFlow, digest
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey
from switch_core.outbound import OutboundPolicy, OutboundURLRefused


def _keyring() -> Keyring:
    return Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-calendly!!!!"),),
        legacy_secret=None,
    )


def _broker(
    flag_on: bool,
    *,
    adapters: dict[str, Any] | None = None,
    public_url: str | None = "https://switch.example.test",
) -> ServiceBroker:
    return ServiceBroker(
        session_factory=None,  # type: ignore[arg-type]
        keyring=_keyring(),
        catalog=CATALOG,
        adapters=adapters if adapters is not None else {},
        organization_apps=None,
        disabled={},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=1),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=public_url,
        allow_non_expiring_keys=False,
        feature_flags={EXPERIMENTAL_CONNECTORS: flag_on},
    )


def test_calendly_catalog_gating_pick_level_and_classification() -> None:
    entry = CATALOG["calendly"]
    defn = entry.definition
    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.adapter == "oauth"
    assert defn.category == "Meetings"
    assert defn.publisher == "Calendly"
    assert defn.links is not None
    assert (
        defn.links.documentation
        == "https://developer.calendly.com/docs/mcp/calendly-mcp-server"
    )
    assert defn.links.support == "https://help.calendly.com"
    assert defn.links.privacy == "https://calendly.com/legal/privacy-notice"

    oauth = defn.auth.oauth
    assert oauth is not None
    assert oauth.registration == "dynamic"
    assert oauth.redirect == ["core"]
    assert oauth.plain_client_name is True
    assert (
        client_name("https://switch.example.test", "local", plain=True)
        == "Switch - switch-example-test"
    )
    with pytest.raises(ValueError, match="plain_client_name"):
        OAuthClient(
            registration="static",
            client_settings="CALENDLY",
            redirect=["core"],
            plain_client_name=True,
            remove_access="Remove in settings",
        )
    assert oauth.loopback_ports is None
    assert oauth.manual_sign_in is False
    assert oauth.revocation_url is None
    assert oauth.revocation_discovered is False
    assert oauth.remove_access is not None
    assert "https://calendly.com/integrations" in oauth.remove_access

    assert defn.auth.refresh == "rotating"
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 7200)

    assert defn.mcp is not None
    assert [(s.name, s.url) for s in defn.mcp.servers] == [
        ("calendly", "https://mcp.calendly.com/")
    ]

    identity = defn.auth.identity
    assert identity is not None
    assert (identity.url, identity.mcp_tool) == (None, "users-get_current_user")
    assert identity.account_id == "resource.uri"
    assert identity.label == "resource.email"

    # Connect-level ceiling picker separates Read vs Write scopes
    assert defn.pick_level_at_connect is True
    assert connect_levels(defn) == ["read", "write"]
    assert defn.access is not None
    assert defn.access.read is not None and defn.access.write is not None
    assert defn.access.read.scopes == [
        "mcp:scheduling:read",
        "mcp:contacts:read",
        "mcp:notetaker:read",
    ]
    assert defn.access.write.scopes == [
        "mcp:scheduling:read",
        "mcp:scheduling:write",
        "mcp:contacts:read",
        "mcp:contacts:write",
        "mcp:notetaker:read",
    ]
    assert "mcp:scheduling:write" not in defn.access.read.scopes
    assert "mcp:contacts:write" not in defn.access.read.scopes

    # 3-tier classification with live-captured destructive & never overrides
    assert defn.tools is not None and defn.tools.mode == "classified"
    assert (
        defn.classify_tool(
            "meetings-cancel_event", read_only_hint=False, destructive_hint=False
        )
        == "destructive"
    )
    assert (
        defn.classify_tool(
            "meetings-cancel_event", read_only_hint=True, destructive_hint=False
        )
        == "destructive"
    )
    assert (
        defn.classify_tool(
            "users-get_current_user", read_only_hint=True, destructive_hint=False
        )
        == "read"
    )
    assert (
        defn.classify_tool(
            "meetings-create_event", read_only_hint=False, destructive_hint=False
        )
        == "write"
    )
    assert (
        defn.classify_tool(
            "contacts-delete_contact", read_only_hint=False, destructive_hint=True
        )
        == "destructive"
    )
    for blocked in (
        "organizations-create_organization_invitation",
        "organizations-revoke_organization_invitation",
    ):
        assert (
            defn.classify_tool(blocked, read_only_hint=True, destructive_hint=False)
            is None
        )

    # Skill file shipped and passes credential hygiene rules
    skill = entry.skill_files["SKILL.md"]
    assert skill.startswith("---\nname: calendly\n")
    assert "users-get_current_user" in skill
    assert "meetings-cancel_event" in skill
    lower_skill = skill.lower()
    for forbidden in SKILL_FORBIDDEN:
        assert forbidden.lower() not in lower_skill

    # Experimental feature flag gating
    broker_off = _broker(False)
    assert broker_off.is_enabled("calendly") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("calendly")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("calendly") is True
    assert broker_on.is_experimental("calendly") is True


def test_calendly_build_adapters_requires_public_url_when_flag_enabled() -> None:
    http = httpx.AsyncClient()
    reg_no_public = ClientRegistration(
        session_factory=async_sessionmaker(),
        keyring=_keyring(),
        public_url=None,
        server_name="switch.local",
    )
    # Flag off: calendly is skipped even when GATEWAY_PUBLIC_URL is unset
    adapters_off = build_adapters(
        CATALOG,
        github_app=None,
        oauth_clients={},
        http=http,
        registration=reg_no_public,
        feature_flags={EXPERIMENTAL_CONNECTORS: False},
    )
    assert "calendly" not in adapters_off

    # Flag on + no public URL: dynamic + redirect:[core] fails loudly at startup
    with pytest.raises(ServiceSetupError, match="GATEWAY_PUBLIC_URL"):
        build_adapters(
            CATALOG,
            github_app=None,
            oauth_clients={},
            http=http,
            registration=reg_no_public,
            feature_flags={EXPERIMENTAL_CONNECTORS: True},
        )

    # Flag on + HTTPS public URL: registers Core HTTPS callback only
    public_url = "https://switch.example.test"
    reg_with_public = ClientRegistration(
        session_factory=async_sessionmaker(),
        keyring=_keyring(),
        public_url=public_url,
        server_name="switch.example.test",
    )
    adapters_on = build_adapters(
        CATALOG,
        github_app=None,
        oauth_clients={},
        http=http,
        registration=reg_with_public,
        feature_flags={EXPERIMENTAL_CONNECTORS: True},
    )
    adapter = adapters_on["calendly"]
    assert isinstance(adapter, OAuthAdapter)
    client = adapter._client
    assert isinstance(client, RegisteredClient)
    assert client._request["redirect_uris"] == [core_callback(public_url, "calendly")]
    assert client._request["scope"] == (
        "mcp:scheduling:read mcp:contacts:read mcp:notetaker:read "
        "mcp:scheduling:write mcp:contacts:write"
    )

    defn = CATALOG["calendly"].definition
    flows_no_public = ServiceFlows(
        None, {}, SignInFlows(async_sessionmaker(), _keyring()), "auto", frozenset()
    )
    assert flows_no_public.mode(defn) is None
    assert flows_no_public.web_ready(defn) is False

    flows_public = ServiceFlows(
        public_url,
        {},
        SignInFlows(async_sessionmaker(), _keyring()),
        "auto",
        frozenset(),
    )
    assert flows_public.mode(defn) == "core"
    assert flows_public.web_ready(defn) is True


async def test_calendly_discovery_dcr_pkce_scopes_identity_refresh_and_disconnect() -> (
    None
):
    defn = CATALOG["calendly"].definition
    assert defn.auth.oauth is not None
    assert defn.access is not None and defn.access.read is not None
    assert defn.access.write is not None

    dcr_requests: list[dict[str, object]] = []
    seen_urls: list[str] = []
    used_refresh_tokens: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if url == "https://mcp.calendly.com/" and request.method == "POST":
            return httpx.Response(401)
        if url == "https://mcp.calendly.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.calendly.com/",
                    "authorization_servers": ["https://calendly.com/"],
                    "scopes_supported": [
                        "mcp:scheduling:read",
                        "mcp:scheduling:write",
                        "mcp:contacts:read",
                        "mcp:contacts:write",
                        "mcp:notetaker:read",
                    ],
                },
            )
        if url == "https://calendly.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://calendly.com/",
                    "authorization_endpoint": "https://calendly.com/oauth/authorize",
                    "token_endpoint": "https://calendly.com/oauth/token",
                    "registration_endpoint": "https://calendly.com/oauth/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "revocation_endpoint": None,
                    "introspection_endpoint": None,
                },
            )
        if url == "https://calendly.com/oauth/register":
            body = json.loads(request.content.decode())
            dcr_requests.append(body)
            uris = body.get("redirect_uris") or []
            if any(not str(uri).startswith("https://") for uri in uris):
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_redirect_uri",
                        "error_description": "redirect_uri must start with https in Production",
                    },
                )
            return httpx.Response(
                201,
                json={
                    "client_id": "calendly-dcr-client-1",
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "redirect_uris": uris,
                },
            )
        if url == "https://calendly.com/oauth/token":
            form = parse_qs(request.content.decode())
            assert form.get("resource") == ["https://mcp.calendly.com/"]
            if form.get("grant_type") == ["authorization_code"]:
                assert form.get("code_verifier") == ["calendly-verifier-123"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "calendly-access-1",
                        "refresh_token": "calendly-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 7200,
                        "scope": (
                            "mcp:scheduling:read mcp:scheduling:write "
                            "mcp:contacts:read mcp:contacts:write mcp:notetaker:read"
                        ),
                    },
                )
            if form.get("grant_type") == ["refresh_token"]:
                token = (form.get("refresh_token") or [""])[0]
                if token in used_refresh_tokens or token != "calendly-refresh-1":
                    return httpx.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "error_description": "Refresh token was already used.",
                        },
                    )
                used_refresh_tokens.add(token)
                return httpx.Response(
                    200,
                    json={
                        "access_token": "calendly-access-2",
                        "refresh_token": "calendly-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 7200,
                    },
                )
        return httpx.Response(404)

    public_url = "https://switch.example.test"
    https_cb = core_callback(public_url, "calendly")
    expected_redirects = redirect_uris(
        "calendly",
        defn.auth.oauth.redirect,
        public_url,
        defn.auth.oauth.loopback_ports,
    )
    assert expected_redirects == [https_cb]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        # DCR rejects http://127.0.0.1 redirect URIs (matching live probe 2026-12-11)
        bad_dcr = RegisteredClient(
            service="calendly",
            name="Calendly",
            session_factory=async_sessionmaker(),
            keyring=_keyring(),
            http=http,
            client_name="Switch (switch.example.test)",
            redirect_uris=[loopback_redirect(39231)],
            scopes=defn.access.write.scopes or [],
        )
        with pytest.raises(ServiceAdapterError):
            await bad_dcr._register("https://calendly.com/oauth/register")

        # DCR succeeds with HTTPS Core callback as public PKCE client
        dcr = RegisteredClient(
            service="calendly",
            name="Calendly",
            session_factory=async_sessionmaker(),
            keyring=_keyring(),
            http=http,
            client_name=client_name("https://switch.example.test", "local", plain=True),
            redirect_uris=expected_redirects,
            scopes=defn.access.write.scopes or [],
        )
        adapter = OAuthAdapter(
            defn,
            StaticClient(
                OAuthClientCredentials(
                    "calendly-dcr-client-1",
                    None,
                    authentication=None,
                    pinned_choices={},
                )
            ),
            http,
        )

        endpoints = await adapter.endpoints({})
        assert endpoints.authorization == "https://calendly.com/oauth/authorize"
        assert endpoints.token == "https://calendly.com/oauth/token"
        assert endpoints.registration == "https://calendly.com/oauth/register"
        assert endpoints.revocation is None
        assert endpoints.introspection is None
        assert endpoints.resource == "https://mcp.calendly.com/"
        assert (
            "https://mcp.calendly.com/.well-known/oauth-protected-resource" in seen_urls
        )
        assert (
            "https://calendly.com/.well-known/oauth-authorization-server" in seen_urls
        )

        registered = await dcr._register(endpoints.registration)
        assert registered["client_id"] == "calendly-dcr-client-1"
        assert dcr_requests[-1]["token_endpoint_auth_method"] == "none"
        assert dcr_requests[-1]["redirect_uris"] == [https_cb]

        # Read-only connect-time scope ceiling over Core HTTPS callback
        read_url = await adapter.authorization_url(
            redirect_uri=https_cb,
            state="calendly-state-read",
            code_challenge="calendly-challenge-read",
            scopes=defn.access.read.scopes or [],
            choices={},
        )
        read_qs = parse_qs(urlsplit(read_url).query)
        assert read_qs["code_challenge_method"] == ["S256"]
        assert read_qs["code_challenge"] == ["calendly-challenge-read"]
        assert read_qs["state"] == ["calendly-state-read"]
        assert read_qs["redirect_uri"] == [https_cb]
        assert read_qs["resource"] == ["https://mcp.calendly.com/"]
        assert read_qs["scope"] == [
            "mcp:scheduling:read mcp:contacts:read mcp:notetaker:read"
        ]

        # Write connect-time scope ceiling over Core HTTPS callback
        write_url = await adapter.authorization_url(
            redirect_uri=https_cb,
            state="calendly-state-write",
            code_challenge="calendly-challenge-write",
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        write_qs = parse_qs(urlsplit(write_url).query)
        assert write_qs["scope"] == [
            "mcp:scheduling:read mcp:scheduling:write "
            "mcp:contacts:read mcp:contacts:write mcp:notetaker:read"
        ]

        # Authorization code exchange with PKCE verifier
        sign_in = await adapter.exchange_code(
            code="calendly-code-1",
            verifier="calendly-verifier-123",
            redirect_uri=https_cb,
            scopes=defn.access.write.scopes or [],
            choices={},
        )
        assert sign_in.client_id == "calendly-dcr-client-1"
        assert sign_in.granted_scopes == [
            "mcp:scheduling:read",
            "mcp:scheduling:write",
            "mcp:contacts:read",
            "mcp:contacts:write",
            "mcp:notetaker:read",
        ]

        # MCP identity probe refuses unguarded HTTP client (outbound SSRF policy)
        with pytest.raises(ServiceAdapterError, match="outbound policy"):
            await adapter.identify_sign_in(sign_in, {})

        # Account identity extraction from Calendly `users-get_current_user` shape
        identity = adapter._identity_of(
            {
                "resource": {
                    "uri": "https://api.calendly.com/users/AAAAAAAAAAAAAAAA",
                    "name": "Ada Lovelace",
                    "email": "ada@example.test",
                    "current_organization": (
                        "https://api.calendly.com/organizations/BBBBBBBBBBBBBBBB"
                    ),
                }
            }
        )
        assert identity.account_id == "https://api.calendly.com/users/AAAAAAAAAAAAAAAA"
        assert identity.label == "ada@example.test"

        # Missing resource.uri fails loudly
        with pytest.raises(ServiceAdapterError, match="account's id"):
            adapter._identity_of({"resource": {"email": "ada@example.test"}})

        # Rotating refresh token exchange invalidates prior refresh token
        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "calendly-access-2"
        assert rotated.values["refresh_token"] == "calendly-refresh-2"
        with pytest.raises(ReauthorizationRequiredError):
            await adapter.refresh(sign_in.secret)

        # Disconnect surfaces remove_access instructions (no RFC 7009 endpoint)
        with pytest.raises(ConnectionNotRevocable) as exc:
            await adapter.revoke_connection(rotated, "oauth")
        assert defn.auth.oauth.remove_access is not None
        assert str(exc.value) == defn.auth.oauth.remove_access


async def test_calendly_state_replay_and_csrf_nonce_are_rejected() -> None:
    class _InMemorySignInFlows:
        def __init__(self, initial: StoredFlow) -> None:
            self.stored = initial

        async def advance(
            self,
            flow: StoredFlow,
            *,
            expect: tuple[str, ...],
            to: str,
            changes: dict[str, Any],
        ) -> StoredFlow | None:
            if self.stored.state != flow.state or self.stored.status not in expect:
                return None
            self.stored = replace(self.stored, status=to, **changes)
            return self.stored

    nonce = "browser-csrf-nonce-calendly"
    stored = StoredFlow(
        state="calendly-one-time-state",
        tenant_id="tenant-1",
        kind="service",
        service="calendly",
        user_id="user-1",
        status="authorizing",
        mode="core",
        port=39231,
        redirect_uri=core_callback("https://switch.example.test", "calendly"),
        owner_label="Ada",
        details={"name": "Calendly"},
        verifier="pkce-verifier",
        completion_secret_hash=digest("completion-secret"),
        browser_nonce_hash=digest(nonce),
        result=None,
        account_label=None,
        error=None,
        warning=None,
    )
    mem_flows = _InMemorySignInFlows(stored)
    flows = ServiceFlows(
        "https://switch.example.test",
        {},
        mem_flows,  # type: ignore[arg-type]
        "auto",
        frozenset(),
    )

    # Wrong CSRF cookie nonce is rejected before consuming the state
    with pytest.raises(FlowError, match="could not be verified"):
        await flows.deliver(
            ServiceFlow(mem_flows.stored),
            code="calendly-code-1",
            error="",
            description=None,
            nonce="wrong-nonce",
        )
    assert mem_flows.stored.status == "authorizing"

    # First callback with matching nonce consumes the state once
    first_flow = ServiceFlow(mem_flows.stored)
    redirect_to = await flows.deliver(
        first_flow,
        code="calendly-code-1",
        error="",
        description=None,
        nonce=nonce,
    )
    assert redirect_to.startswith(loopback_redirect(39231))
    assert mem_flows.stored.status == "delivered"

    # Replaying the same state (even with a stale pre-transition snapshot) is refused
    with pytest.raises(FlowError, match="could not be verified"):
        await flows.deliver(
            first_flow,
            code="calendly-code-1",
            error="",
            description=None,
            nonce=nonce,
        )
    with pytest.raises(FlowError, match="could not be verified"):
        await flows.deliver(
            ServiceFlow(mem_flows.stored),
            code="calendly-code-1",
            error="",
            description=None,
            nonce=nonce,
        )


async def test_calendly_concurrent_refresh_handles_rotation() -> None:
    defn = CATALOG["calendly"].definition
    refresh_calls = 0
    seen_tokens: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        url = str(request.url)
        if url == "https://mcp.calendly.com/":
            return httpx.Response(401)
        if url == "https://mcp.calendly.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.calendly.com/",
                    "authorization_servers": ["https://calendly.com/"],
                },
            )
        if url == "https://calendly.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://calendly.com/",
                    "authorization_endpoint": "https://calendly.com/oauth/authorize",
                    "token_endpoint": "https://calendly.com/oauth/token",
                    "registration_endpoint": "https://calendly.com/oauth/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://calendly.com/oauth/token":
            refresh_calls += 1
            form = parse_qs(request.content.decode())
            rt = (form.get("refresh_token") or [""])[0]
            if rt in seen_tokens:
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_grant",
                        "error_description": "Refresh token already rotated.",
                    },
                )
            seen_tokens.add(rt)
            return httpx.Response(
                200,
                json={
                    "access_token": f"calendly-access-{refresh_calls}",
                    "refresh_token": f"calendly-refresh-next-{refresh_calls}",
                    "token_type": "Bearer",
                    "expires_in": 7200,
                },
            )
        return httpx.Response(404)

    secret = ConnectionSecret(
        {
            "access_token": "calendly-access-0",
            "refresh_token": "calendly-refresh-shared",
            "expires_at": int(datetime.now(UTC).timestamp()) - 10,
            "choices": {},
        }
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = OAuthAdapter(
            defn,
            StaticClient(
                OAuthClientCredentials(
                    "calendly-dcr-client-1",
                    None,
                    authentication=None,
                    pinned_choices={},
                )
            ),
            http,
        )
        # Prime discovery cache, then race two refreshes using the same rotating token
        await adapter.endpoints({})
        results = await asyncio.gather(
            adapter.refresh(secret),
            adapter.refresh(secret),
            return_exceptions=True,
        )
        successes = [r for r in results if isinstance(r, ConnectionSecret)]
        failures = [r for r in results if isinstance(r, ReauthorizationRequiredError)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert successes[0].values["refresh_token"].startswith("calendly-refresh-next-")


async def test_calendly_disconnect_surfaces_remove_access_and_revokes_pending_issuances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defn = CATALOG["calendly"].definition
    assert defn.auth.oauth is not None and defn.auth.oauth.remove_access is not None

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(404))
    ) as http:
        adapter = OAuthAdapter(
            defn,
            StaticClient(
                OAuthClientCredentials(
                    "calendly-dcr-client-1",
                    None,
                    authentication=None,
                    pinned_choices={},
                )
            ),
            http,
        )
        broker = _broker(True, adapters={"calendly": adapter})

        revoked_calls: list[tuple[Any, ...]] = []

        async def _fake_kept(_service: str, _signed_in: BrokerSignIn) -> list[str]:
            return []

        async def _fake_revoker(
            _service: str,
            _oauth_client_id: str | None,
            _choices: dict[str, str],
        ) -> OAuthAdapter:
            return adapter

        async def _fake_revoke_withdrawn(
            _session: Any,
            conditions: tuple[Any, ...],
            *,
            ended: frozenset[str] = frozenset(),
        ) -> str | None:
            revoked_calls.append((conditions, ended))
            return "Any Calendly access already sent to an agent stays valid until it expires."

        monkeypatch.setattr(broker, "_kept_in_grant", _fake_kept)
        monkeypatch.setattr(broker, "_revoker", _fake_revoker)
        monkeypatch.setattr(broker, "revoke_withdrawn", _fake_revoke_withdrawn)

        signed_in = BrokerSignIn(
            secret=ConnectionSecret(
                {
                    "access_token": "calendly-access-2",
                    "refresh_token": "calendly-refresh-2",
                    "choices": {},
                }
            ),
            oauth_client_id="calendly-dcr-client-1",
            choices={},
            method="oauth",
            account_id="https://api.calendly.com/users/AAAAAAAAAAAAAAAA",
        )
        warning = await broker.finish_disconnect(
            None,  # type: ignore[arg-type]
            "user-1",
            [("calendly", signed_in)],
        )
        assert warning is not None
        assert len(revoked_calls) == 1
        # Because Calendly has no RFC 7009 revocation endpoint, `ended` is empty
        # so pending token issuances are queued/checked and warned appropriately.
        assert revoked_calls[0][1] == frozenset()
        assert "Any Calendly access already sent to an agent" in warning
        assert defn.auth.oauth.remove_access in warning
        assert warning.endswith(defn.auth.oauth.remove_access)


async def test_calendly_discovery_refuses_redirects_bad_pkce_hostile_prm_and_ssrf() -> (
    None
):
    defn = CATALOG["calendly"].definition
    client = StaticClient(
        OAuthClientCredentials(
            "calendly-client", None, authentication=None, pinned_choices={}
        )
    )

    # 1. Refuses HTTP redirects (metadata IP SSRF, follow_redirects=False)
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

    # 2. Refuses hostile PRM naming a different resource origin
    def hostile_prm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.calendly.com/":
            return httpx.Response(401)
        if url == "https://mcp.calendly.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://evil.example.test/",
                    "authorization_servers": ["https://evil.example.test/"],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(hostile_prm_handler)
    ) as http:
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError, match="another server"):
            await adapter.endpoints({})

    # 3. Refuses authorization server without PKCE S256
    def no_s256_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.calendly.com/":
            return httpx.Response(401)
        if url == "https://mcp.calendly.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.calendly.com/",
                    "authorization_servers": ["https://calendly.com/"],
                },
            )
        if url == "https://calendly.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://calendly.com/",
                    "authorization_endpoint": "https://calendly.com/oauth/authorize",
                    "token_endpoint": "https://calendly.com/oauth/token",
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

    # 4. Outbound SSRF policy rejects loopback, private, and cloud metadata IPs
    policy = OutboundPolicy.parse("")
    for forbidden_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/",
        "https://10.0.0.1/",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(forbidden_url, schemes=("https",))


async def test_calendly_drift_probe_discovers_and_probes_calendly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_root = Path(__file__).resolve().parents[4]
    probe_path = repo_root / "scripts" / "connector_drift_probe.py"
    spec = importlib.util.spec_from_file_location("connector_drift_probe", probe_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # Dry run discovers enabled Calendly OAuth MCP connector automatically
    exit_code = await module.run_probe(["calendly"], dry_run=True)
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "dry_run": True,
        "targets": [{"service": "calendly", "mcp_url": "https://mcp.calendly.com/"}],
    }

    class _AllowAllPolicy:
        async def check_url(self, url: str, *, schemes: tuple[str, ...] = ()) -> None:
            assert url.startswith("https://")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.calendly.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.calendly.com/",
                    "authorization_servers": ["https://calendly.com/"],
                },
            )
        if url == "https://calendly.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://calendly.com/",
                    "authorization_endpoint": "https://calendly.com/oauth/authorize",
                    "token_endpoint": "https://calendly.com/oauth/token",
                    "registration_endpoint": "https://calendly.com/oauth/register",
                    "code_challenge_methods_supported": ["S256"],
                    "revocation_endpoint": None,
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await module.probe_oauth_discovery(
            http,
            _AllowAllPolicy(),
            "calendly",
            "https://mcp.calendly.com/",
        )
    assert res["status"] == "ok"
    assert res["prm_status"] == 200
    assert res["asm_status"] == 200
    assert res["authorization_server"] == "https://calendly.com"
    assert res["has_registration_endpoint"] is True
    assert res["has_revocation_endpoint"] is False
    assert res["warnings"] == []
    assert res["errors"] == []

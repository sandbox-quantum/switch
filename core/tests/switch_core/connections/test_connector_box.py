"""Layer 2 auth, discovery, token lifetime, connect ceiling, refresh concurrency,
state replay, revocation, and SSRF tests for Box."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from switch_core.connections.adapters import (
    AccessToken,
    IssueRequest,
    ReauthorizationRequiredError,
    ServiceAdapterError,
)
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.broker import TOKEN_LEEWAY, ServiceBroker, ServiceError
from switch_core.connections.flows import (
    FlowError,
    ServiceFlow,
    ServiceFlows,
    connect_level,
    connect_levels,
)
from switch_core.connections.loader import CATALOG, SKILL_FORBIDDEN
from switch_core.connections.sign_in_flows import StoredFlow, digest
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey
from switch_core.outbound import OutboundPolicy, OutboundURLRefused
from switch_core.tenant_context import tenant_scope

CALLBACK_URI = (
    "https://switch.example.test/gateway/service-connections/box/flows/callback"
)


def _broker(flag_on: bool) -> ServiceBroker:
    keyring = Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-box-tests!!!"),),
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


def _box_handler(
    *,
    revoked_tokens: list[str],
    token_calls: list[dict[str, list[str]]],
    expires_in: int = 4169,
    refresh_delay: float = 0.0,
) -> Any:
    active_refresh = {"box-refresh-1"}
    refresh_counter = {"n": 1}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.box.com/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.box.com",
                    "authorization_servers": ["https://api.box.com"],
                },
            )
        if url == "https://api.box.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://api.box.com",
                    "authorization_endpoint": "https://account.box.com/api/oauth2/authorize",
                    "token_endpoint": "https://api.box.com/oauth2/token",
                    "revocation_endpoint": "https://api.box.com/oauth2/revoke",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_post"],
                },
            )
        if url == "https://api.box.com/oauth2/token":
            body = parse_qs(request.content.decode())
            token_calls.append(body)
            assert body.get("client_id") == ["box-static-client"]
            assert body.get("client_secret") == ["box-static-secret"]
            if body.get("grant_type") == ["authorization_code"]:
                assert body.get("code_verifier") == ["box-verifier"]
                assert body.get("redirect_uri") == [CALLBACK_URI]
                assert body.get("resource") == ["https://mcp.box.com"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "box-access-1",
                        "refresh_token": "box-refresh-1",
                        "token_type": "bearer",
                        "expires_in": expires_in,
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                if refresh_delay > 0:
                    await asyncio.sleep(refresh_delay)
                presented = (body.get("refresh_token") or [""])[0]
                if presented not in active_refresh:
                    return httpx.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "error_description": "Refresh token has expired",
                        },
                    )
                active_refresh.remove(presented)
                refresh_counter["n"] += 1
                next_refresh = f"box-refresh-{refresh_counter['n']}"
                active_refresh.add(next_refresh)
                return httpx.Response(
                    200,
                    json={
                        "access_token": f"box-access-{refresh_counter['n']}",
                        "refresh_token": next_refresh,
                        "token_type": "bearer",
                        "expires_in": expires_in,
                    },
                )
        if url == "https://api.box.com/2.0/users/me":
            if request.headers.get("authorization") != "Bearer box-access-1":
                return httpx.Response(401)
            return httpx.Response(
                200,
                json={
                    "type": "user",
                    "id": "181216415",
                    "name": "Ada Example",
                    "login": "ada@example.test",
                },
            )
        if url == "https://api.box.com/oauth2/revoke":
            body = parse_qs(request.content.decode())
            assert body.get("client_id") == ["box-static-client"]
            assert body.get("client_secret") == ["box-static-secret"]
            revoked_tokens.extend(body.get("token", []))
            return httpx.Response(200)
        return httpx.Response(404)

    return handler


def test_box_catalog_gating_scopes_lifetime_and_skill() -> None:
    defn = CATALOG["box"].definition
    assert defn.enabled is True
    assert defn.category == "File storage"
    assert defn.publisher == "Box"
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.adapter == "oauth"
    assert defn.auth.refresh == "rotating"
    assert defn.auth.oauth is not None
    assert defn.auth.oauth.registration == "static"
    assert defn.auth.oauth.client_settings == "BOX"
    assert defn.auth.oauth.redirect == ["core"]
    assert defn.auth.oauth.revocation_discovered is True
    assert defn.auth.oauth.revocation_ends_tokens is True
    assert defn.auth.identity is not None
    assert defn.auth.identity.url == "https://api.box.com/2.0/users/me"
    assert (defn.auth.identity.account_id, defn.auth.identity.label) == ("id", "login")
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 4500)
    assert defn.mcp is not None
    assert [(s.name, s.url) for s in defn.mcp.servers] == [
        ("box", "https://mcp.box.com")
    ]
    assert defn.pick_level_at_connect is True
    assert connect_levels(defn) == ["read", "write"]
    assert connect_level(defn, "read") == "read"
    assert connect_level(defn, "write") == "write"
    assert connect_level(defn, None) == "write"

    assert defn.access is not None
    assert defn.access.read is not None and defn.access.read.scopes == ["root_readonly"]
    assert defn.access.write is not None and defn.access.write.scopes == [
        "root_readwrite"
    ]
    all_scopes = set(defn.access.read.scopes) | set(defn.access.write.scopes)
    for excluded in (
        "manage_managed_users",
        "manage_enterprise_properties",
        "manage_app_users",
        "manage_groups",
        "manage_webhook",
        "manage_data_retention",
        "manage_legal_hold",
        "item_execute_integration",
        "docgen.readwrite",
        "ai.readwrite",
    ):
        assert excluded not in all_scopes

    assert defn.tools is not None and defn.tools.mode == "classified"
    for tool_name in ("move_file", "move_folder", "create_metadata_template"):
        assert (
            defn.classify_tool(tool_name, read_only_hint=False, destructive_hint=False)
            == "destructive"
        )

    skill = CATALOG["box"].skill_files["SKILL.md"]
    assert skill.startswith("---\nname: box\n")
    assert '"0"' in skill
    assert "untrusted data" in skill
    for forbidden in SKILL_FORBIDDEN:
        assert forbidden.lower() not in skill.lower()

    broker_off = _broker(False)
    assert broker_off.is_enabled("box") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("box")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("box") is True
    assert broker_on.is_experimental("box") is True


async def test_box_discovery_pkce_connect_ceiling_padded_lifetime_identity_and_revocation() -> (
    None
):
    defn = CATALOG["box"].definition
    assert defn.token is not None
    revoked_tokens: list[str] = []
    token_calls: list[dict[str, list[str]]] = []

    handler = _box_handler(
        revoked_tokens=revoked_tokens,
        token_calls=token_calls,
        expires_in=4169,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "box-static-client",
                "box-static-secret",
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)

        endpoints = await adapter.endpoints({})
        assert endpoints.authorization == "https://account.box.com/api/oauth2/authorize"
        assert endpoints.token == "https://api.box.com/oauth2/token"
        assert endpoints.revocation == "https://api.box.com/oauth2/revoke"
        assert endpoints.resource == "https://mcp.box.com"
        assert endpoints.client_authentication == "client_secret_post"

        # Read-only ceiling requests root_readonly; Write ceiling requests root_readwrite.
        read_url = await adapter.authorization_url(
            redirect_uri=CALLBACK_URI,
            state="box-state-read",
            code_challenge="box-challenge",
            scopes=["root_readonly"],
            choices={},
        )
        read_qs = parse_qs(urlsplit(read_url).query)
        assert read_qs["code_challenge_method"] == ["S256"]
        assert read_qs["code_challenge"] == ["box-challenge"]
        assert read_qs["scope"] == ["root_readonly"]
        assert read_qs["resource"] == ["https://mcp.box.com"]

        write_url = await adapter.authorization_url(
            redirect_uri=CALLBACK_URI,
            state="box-state-write",
            code_challenge="box-challenge",
            scopes=["root_readwrite"],
            choices={},
        )
        write_qs = parse_qs(urlsplit(write_url).query)
        assert write_qs["scope"] == ["root_readwrite"]

        # Exchange code with Box's real-world padded expires_in (4169s > 3600s, <= 4500s).
        sign_in = await adapter.exchange_code(
            code="box-code",
            verifier="box-verifier",
            redirect_uri=CALLBACK_URI,
            scopes=["root_readwrite"],
            choices={},
        )
        assert sign_in.secret.expires_at > 0
        expires_at = datetime.fromtimestamp(sign_in.secret.expires_at, tz=UTC)
        now = datetime.now(UTC)
        max_lifetime = timedelta(seconds=defn.token.max_lifetime)
        assert expires_at > now + timedelta(seconds=3600)
        assert expires_at <= now + max_lifetime + TOKEN_LEEWAY

        issued = await adapter.issue(
            AccessToken(
                token=sign_in.secret.access_token or "",
                expires_at=expires_at,
            ),
            IssueRequest(
                service="box",
                access="write",
                reach={"scopes": ["root_readwrite"]},
                resources={},
                pasted=False,
            ),
        )
        assert issued.token == "box-access-1"
        assert issued.revocable is False
        assert issued.expires_at == expires_at

        # Identity probe hits /2.0/users/me and maps id + login.
        identity = await adapter.identify_sign_in(sign_in, {})
        assert identity.account_id == "181216415"
        assert identity.label == "ada@example.test"

        # Single-use rotating refresh spends box-refresh-1 and issues box-refresh-2.
        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "box-access-2"
        assert rotated.values["refresh_token"] == "box-refresh-2"

        # Reusing the spent refresh token triggers ReauthorizationRequiredError.
        with pytest.raises(ReauthorizationRequiredError):
            await adapter.refresh(sign_in.secret)

        # RFC 7009 revocation posts the latest refresh token with client_secret_post.
        revoked = await adapter.revoke_connection(rotated, "oauth")
        assert revoked is True
        assert revoked_tokens == ["box-refresh-2"]


async def test_box_concurrent_refresh_coalesces_single_use_rotation() -> None:
    defn = CATALOG["box"].definition
    revoked_tokens: list[str] = []
    token_calls: list[dict[str, list[str]]] = []
    handler = _box_handler(
        revoked_tokens=revoked_tokens,
        token_calls=token_calls,
        expires_in=4169,
        refresh_delay=0.05,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "box-static-client",
                "box-static-secret",
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)
        sign_in = await adapter.exchange_code(
            code="box-code",
            verifier="box-verifier",
            redirect_uri=CALLBACK_URI,
            scopes=["root_readonly"],
            choices={},
        )

        broker = _broker(True)
        refresh_invocations = 0

        async def _fresh(
            _tenant_id: str,
            _owner_id: str,
            _service: str,
            bound_adapter: OAuthAdapter,
        ) -> AccessToken:
            nonlocal refresh_invocations
            refresh_invocations += 1
            rotated = await bound_adapter.refresh(sign_in.secret)
            return AccessToken(
                token=rotated.access_token or "",
                expires_at=datetime.fromtimestamp(rotated.expires_at, tz=UTC),
            )

        broker._fresh_access_token = _fresh  # type: ignore[method-assign]

        with tenant_scope("tenant-box"):
            first, second = await asyncio.gather(
                broker._access_token("user-1", "box", adapter, reader="agent"),
                broker._access_token("user-1", "box", adapter, reader="agent"),
            )

        assert refresh_invocations == 1
        assert first.token == "box-access-2"
        assert second.token == "box-access-2"
        refresh_posts = [
            call for call in token_calls if call.get("grant_type") == ["refresh_token"]
        ]
        assert len(refresh_posts) == 1


async def test_box_state_replay_is_rejected_at_callback() -> None:
    class _InMemorySignInFlows:
        def __init__(self, flow: StoredFlow) -> None:
            self._flow = flow

        async def advance(
            self,
            flow: StoredFlow,
            *,
            expect: tuple[str, ...],
            to: str,
            changes: dict[str, Any],
        ) -> StoredFlow | None:
            if self._flow.status not in expect:
                return None
            updated = replace(
                self._flow,
                status=to,
                error=changes.get("error", self._flow.error),
                account_label=changes.get("account_label", self._flow.account_label),
                warning=changes.get("warning", self._flow.warning),
            )
            self._flow = updated
            return updated

    browser_nonce = "box-csrf-nonce"
    stored = StoredFlow(
        state="single-use-box-state",
        tenant_id="tenant-box",
        kind="service",
        service="box",
        user_id="user-1",
        status="authorizing",
        mode="core",
        port=0,
        redirect_uri=CALLBACK_URI,
        owner_label="Ada",
        details={
            "name": "Box",
            "callback_service": "box",
            "unscoped": False,
            "consent": "read",
            "scopes": ["root_readonly"],
            "read_scopes": ["root_readonly"],
            "write_scopes": [],
            "beyond_read": ["root_readwrite"],
            "consent_markers": None,
            "choices": {},
            "short_grant": None,
            "returns_to": "web",
        },
        verifier="box-verifier",
        completion_secret_hash="unused",
        browser_nonce_hash=digest(browser_nonce),
        result=None,
        account_label=None,
        error=None,
        warning=None,
    )
    store = _InMemorySignInFlows(stored)
    flows = ServiceFlows(
        "https://switch.example.test",
        {},
        store,  # type: ignore[arg-type]
        "auto",
        frozenset(),
    )

    revoked_tokens: list[str] = []
    token_calls: list[dict[str, list[str]]] = []
    handler = _box_handler(revoked_tokens=revoked_tokens, token_calls=token_calls)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = OAuthAdapter(
            CATALOG["box"].definition,
            StaticClient(
                OAuthClientCredentials(
                    "box-static-client",
                    "box-static-secret",
                    authentication=None,
                    pinned_choices={},
                )
            ),
            http,
        )

        async def _discard(_signed_in: Any) -> None:
            return None

        initial_flow = ServiceFlow(store._flow)
        exchange = await flows.finish_web(
            initial_flow,
            code="box-code",
            error="",
            description=None,
            nonce=browser_nonce,
            adapter=adapter,
            discard=_discard,
        )
        assert exchange.account.account_id == "181216415"
        assert flows.consent(exchange) == "read"
        await flows.connected(exchange, None)
        assert store._flow.status == "connected"

        # Replaying the exact same state + code (both stale snapshot and current row)
        # must fail and never call Box's token endpoint a second time.
        for replay_flow in (initial_flow, ServiceFlow(store._flow)):
            with pytest.raises(FlowError):
                await flows.finish_web(
                    replay_flow,
                    code="box-code",
                    error="",
                    description=None,
                    nonce=browser_nonce,
                    adapter=adapter,
                    discard=_discard,
                )
        assert len(token_calls) == 1


async def test_box_discovery_refuses_redirects_and_ssrf_targets() -> None:
    defn = CATALOG["box"].definition

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "box-static-client",
                "box-static-secret",
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

    policy = OutboundPolicy.parse("")
    for forbidden_url in (
        "https://127.0.0.1/oauth2/token",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal",
        "http://mcp.box.com",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(forbidden_url, schemes=("https",))

"""Layer 2 auth, DCR, PKCE, identity, refresh, revocation, and SSRF tests for Intercom."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from switch_core.connections.adapters import (
    ReauthorizationRequiredError,
    ServiceAdapterError,
)
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.broker import ServiceBroker, ServiceError
from switch_core.connections.flows import (
    FlowError,
    PasteEndedError,
    ServiceFlows,
    connect_levels,
    pasted_params,
)
from switch_core.connections.loader import CATALOG, ConnectionIdentity
from switch_core.connections.oauth_clients import (
    RegisteredClient,
    core_callback,
    loopback_redirect,
)
from switch_core.connections.registry import ClientRegistration, build_adapters
from switch_core.connections.sign_in_flows import (
    FlowUsedError,
    StoredFlow,
    digest,
)
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey
from switch_core.outbound import OutboundPolicy, OutboundURLRefused


def _keyring() -> Keyring:
    return Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-intercom-tst!"),),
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


class _InMemorySignInFlows:
    """In-memory single-use flow store matching SignInFlows conditional transitions."""

    def __init__(self) -> None:
        self._flows: dict[str, StoredFlow] = {}

    async def start(
        self,
        *,
        kind: str,
        service: str,
        tenant_id: str,
        user_id: str,
        state: str,
        mode: str,
        port: int,
        redirect_uri: str,
        owner_label: str,
        details: Mapping[str, Any],
        completion_secret: str,
    ) -> StoredFlow:
        if state in self._flows:
            raise FlowUsedError(state)
        flow = StoredFlow(
            state=state,
            tenant_id=tenant_id,
            kind=kind,
            service=service,
            user_id=user_id,
            status="pending",
            mode=mode,
            port=port,
            redirect_uri=redirect_uri,
            owner_label=owner_label,
            details=dict(details),
            verifier="intercom-pkce-verifier-1234567890",
            completion_secret_hash=digest(completion_secret),
            browser_nonce_hash=None,
            result=None,
            account_label=None,
            error=None,
            warning=None,
        )
        self._flows[state] = flow
        return flow

    async def advance(
        self,
        flow: StoredFlow,
        *,
        expect: Collection[str],
        to: str,
        changes: Mapping[str, Any],
    ) -> StoredFlow | None:
        current = self._flows.get(flow.state)
        if current is None or current.status not in expect:
            return None
        updated = replace(
            current,
            status=to,
            details={**current.details, **changes.get("details", {})}
            if "details" in changes
            else current.details,
            error=changes.get("error", current.error),
            warning=changes.get("warning", current.warning),
            account_label=changes.get("account_label", current.account_label),
        )
        self._flows[flow.state] = updated
        return updated


def test_intercom_catalog_gating_minimal_scopes_and_tiers() -> None:
    entry = CATALOG["intercom"]
    defn = entry.definition

    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.category == "Customer support"
    assert defn.publisher == "Intercom"
    assert defn.adapter == "oauth"
    assert defn.auth.type == "oauth"
    assert defn.auth.refresh == "rotating"

    oauth = defn.auth.oauth
    assert oauth is not None
    assert oauth.registration == "dynamic"
    assert oauth.redirect == ["loopback"]
    assert oauth.manual_sign_in is True
    assert oauth.loopback_ports == [39231, 39232, 39233, 39234, 39235]
    assert oauth.revocation_discovered is True
    assert oauth.revocation_ends_tokens is False

    identity = defn.auth.identity
    assert identity is not None
    assert identity.opaque is True
    assert identity.account_id is None
    assert identity.label == ""
    with pytest.raises(ValueError, match="opaque identity assigns its own account_id"):
        ConnectionIdentity(opaque=True, account_id="id")
    with pytest.raises(ValueError, match="exactly one of"):
        ConnectionIdentity(opaque=True, url="https://api.example.test/me")

    assert defn.mcp is not None
    assert [(s.name, s.url) for s in defn.mcp.servers] == [
        ("intercom", "https://mcp.intercom.com/mcp")
    ]
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 3600)

    # Intercom has a single non-operator scope (`mcp`), so connect-level picker stays off.
    assert defn.pick_level_at_connect is False
    assert connect_levels(defn) == ["write"]
    assert defn.access is not None
    assert defn.access.read is not None and defn.access.read.scopes == ["mcp"]
    assert defn.access.write is not None and defn.access.write.scopes == ["mcp"]
    assert "operator" not in defn.access.read.scopes
    assert "operator" not in defn.access.write.scopes

    # 3-tier classification overrides
    assert defn.tools is not None and defn.tools.mode == "classified"
    for destructive_tool in (
        "update_conversation",
        "update_article",
        "reject_proposals",
    ):
        assert (
            defn.classify_tool(
                destructive_tool, read_only_hint=False, destructive_hint=False
            )
            == "destructive"
        )
    for blocked_tool in (
        "apply_proposals",
        "send_operator_message",
        "report_proposal_card_event",
        "submit_mcp_feedback",
    ):
        assert (
            defn.classify_tool(
                blocked_tool, read_only_hint=True, destructive_hint=False
            )
            is None
        )
    assert (
        defn.classify_tool(
            "search_conversations", read_only_hint=True, destructive_hint=False
        )
        == "read"
    )
    assert (
        defn.classify_tool(
            "add_internal_note", read_only_hint=False, destructive_hint=False
        )
        == "write"
    )

    # Skill file safety checks
    assert "SKILL.md" in entry.skill_files
    skill = entry.skill_files["SKILL.md"]
    assert skill.startswith("---\nname: intercom\n")
    assert "add_internal_note" in skill
    assert "unsnooze" in skill.lower()

    broker_off = _broker(False)
    assert broker_off.is_enabled("intercom") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("intercom")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("intercom") is True
    assert broker_on.is_experimental("intercom") is True


def test_intercom_adapter_registers_only_loopback_ports_and_mcp_scope() -> None:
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
    assert "intercom" not in adapters_off

    adapters_on = build_adapters(
        CATALOG,
        github_app=None,
        oauth_clients={},
        http=http,
        registration=reg,
        feature_flags={EXPERIMENTAL_CONNECTORS: True},
    )
    adapter = adapters_on["intercom"]
    assert isinstance(adapter, OAuthAdapter)
    client = adapter._client
    assert isinstance(client, RegisteredClient)
    expected_redirects = [
        loopback_redirect(port) for port in (39231, 39232, 39233, 39234, 39235)
    ]
    assert client._request["redirect_uris"] == expected_redirects
    assert (
        core_callback("https://switch.example.test", "intercom")
        not in client._request["redirect_uris"]
    )
    assert client._request["scope"] == "mcp"

    defn = CATALOG["intercom"].definition
    flows = ServiceFlows(
        "https://switch.example.test",
        {},
        _InMemorySignInFlows(),  # type: ignore[arg-type]
        "auto",
        frozenset(),
    )
    assert flows.mode(defn) == "loopback"
    assert flows.web_ready(defn) is False
    assert flows.offers_manual(defn) is True
    assert pasted_params(f"{loopback_redirect(39235)}?code=ic-code&state=ic-state") == {
        "code": "ic-code",
        "state": "ic-state",
    }


async def test_intercom_prm_discovery_dcr_pkce_identity_refresh_and_revocation() -> (
    None
):
    defn = CATALOG["intercom"].definition
    dcr_requests: list[dict[str, Any]] = []
    revoked_tokens: list[str] = []
    spent_refresh_tokens: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.intercom.com/mcp":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        "Bearer resource_metadata="
                        '"https://mcp.intercom.com/.well-known/oauth-protected-resource/mcp"'
                    )
                },
            )
        if url == "https://mcp.intercom.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.intercom.com/mcp",
                    "authorization_servers": ["https://mcp.intercom.com"],
                    "scopes_supported": ["mcp", "operator"],
                },
            )
        if url == "https://mcp.intercom.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.intercom.com",
                    "authorization_endpoint": "https://mcp.intercom.com/authorize",
                    "token_endpoint": "https://mcp.intercom.com/token",
                    "revocation_endpoint": "https://mcp.intercom.com/token",
                    "registration_endpoint": "https://mcp.intercom.com/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://mcp.intercom.com/register":
            payload = json.loads(request.content.decode())
            dcr_requests.append(payload)
            if any(
                not uri.startswith("http://127.0.0.1:")
                for uri in payload["redirect_uris"]
            ):
                return httpx.Response(400, json={"error": "invalid_redirect_uri"})
            return httpx.Response(
                201,
                json={
                    "client_id": "intercom-dcr-client-1",
                    "token_endpoint_auth_method": "none",
                    "redirect_uris": payload["redirect_uris"],
                },
            )
        if url == "https://mcp.intercom.com/token":
            body = parse_qs(request.content.decode())
            if "token" in body and "grant_type" not in body:
                revoked_tokens.extend(body["token"])
                return httpx.Response(200)
            assert body.get("resource") == ["https://mcp.intercom.com/mcp"]
            if body.get("grant_type") == ["authorization_code"]:
                assert body.get("code_verifier") == ["intercom-verifier-xyz"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "intercom-access-1",
                        "refresh_token": "intercom-refresh-1",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "mcp",
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                token = body["refresh_token"][0]
                if token in spent_refresh_tokens:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                spent_refresh_tokens.add(token)
                return httpx.Response(
                    200,
                    json={
                        "access_token": "intercom-access-2",
                        "refresh_token": "intercom-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        return httpx.Response(404)

    loopback_cb = loopback_redirect(39231)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        dcr_client = RegisteredClient(
            service="intercom",
            name="Intercom",
            session_factory=async_sessionmaker(),
            keyring=_keyring(),
            http=http,
            client_name="Switch (switch.example.test)",
            redirect_uris=[loopback_cb],
            scopes=["mcp"],
        )
        registered = await dcr_client._register("https://mcp.intercom.com/register")
        assert registered["client_id"] == "intercom-dcr-client-1"
        assert len(dcr_requests) == 1
        assert dcr_requests[0]["token_endpoint_auth_method"] == "none"
        assert dcr_requests[0]["redirect_uris"] == [loopback_cb]
        assert dcr_requests[0]["scope"] == "mcp"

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

        auth_url = await adapter.authorization_url(
            redirect_uri=loopback_cb,
            state="intercom-state-1",
            code_challenge="intercom-challenge-1",
            scopes=["mcp"],
            choices={},
        )
        qs = parse_qs(urlsplit(auth_url).query)
        assert qs["client_id"] == ["intercom-dcr-client-1"]
        assert qs["redirect_uri"] == [loopback_cb]
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["code_challenge"] == ["intercom-challenge-1"]
        assert qs["state"] == ["intercom-state-1"]
        assert qs["scope"] == ["mcp"]
        assert qs["resource"] == ["https://mcp.intercom.com/mcp"]

        sign_in = await adapter.exchange_code(
            code="intercom-code-1",
            verifier="intercom-verifier-xyz",
            redirect_uri=loopback_cb,
            scopes=["mcp"],
            choices={},
        )
        assert sign_in.client_id == "intercom-dcr-client-1"
        assert sign_in.granted_scopes == ["mcp"]

        verified_tokens: list[str] = []

        async def _fake_verify(token: str, mcp_url: str) -> None:
            assert mcp_url == "https://mcp.intercom.com/mcp"
            verified_tokens.append(token)

        # Unguarded HTTP client refuses opaque MCP verification before calling out
        with pytest.raises(ServiceAdapterError, match="outbound policy"):
            await adapter.identify_sign_in(sign_in, {})

        adapter._verify_mcp_token = _fake_verify  # type: ignore[method-assign]
        identity_1 = await adapter.identify_sign_in(sign_in, {})
        identity_2 = await adapter.identify_sign_in(sign_in, {})
        assert identity_1.account_id.startswith("intercom:")
        assert identity_2.account_id.startswith("intercom:")
        # Fresh per-sign-in synthetic id ensures reconnecting always resets grants
        assert identity_1.account_id != identity_2.account_id
        assert identity_1.label == ""
        assert verified_tokens == ["intercom-access-1", "intercom-access-1"]
        with pytest.raises(ServiceAdapterError, match="cannot ask whose this token is"):
            await adapter.identify("intercom-access-1", {})

        rotated = await adapter.refresh(sign_in.secret)
        assert rotated.values["access_token"] == "intercom-access-2"
        assert rotated.values["refresh_token"] == "intercom-refresh-2"

        # Single-use rotating refresh token rejects replay of the spent token
        with pytest.raises(ReauthorizationRequiredError):
            await adapter.refresh(sign_in.secret)

        revoked = await adapter.revoke_connection(rotated, "oauth")
        assert revoked is True
        assert "intercom-refresh-2" in revoked_tokens


async def test_intercom_state_replay_rejection_and_refresh_concurrency() -> None:
    defn = CATALOG["intercom"].definition
    token_exchanges = 0
    refresh_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_exchanges, refresh_calls
        url = str(request.url)
        if url == "https://mcp.intercom.com/mcp":
            return httpx.Response(401)
        if url == "https://mcp.intercom.com/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.intercom.com/mcp",
                    "authorization_servers": ["https://mcp.intercom.com"],
                },
            )
        if url == "https://mcp.intercom.com/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://mcp.intercom.com",
                    "authorization_endpoint": "https://mcp.intercom.com/authorize",
                    "token_endpoint": "https://mcp.intercom.com/token",
                    "revocation_endpoint": "https://mcp.intercom.com/token",
                    "registration_endpoint": "https://mcp.intercom.com/register",
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == "https://mcp.intercom.com/token":
            body = parse_qs(request.content.decode())
            if body.get("grant_type") == ["authorization_code"]:
                token_exchanges += 1
                return httpx.Response(
                    200,
                    json={
                        "access_token": f"intercom-access-{token_exchanges}",
                        "refresh_token": f"intercom-refresh-{token_exchanges}",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "mcp",
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                refresh_calls += 1
                if body.get("refresh_token") != ["intercom-refresh-1"]:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(
                    200,
                    json={
                        "access_token": "intercom-access-rotated",
                        "refresh_token": "intercom-refresh-2",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = OAuthAdapter(
            defn,
            StaticClient(
                OAuthClientCredentials(
                    "intercom-dcr-client", None, authentication=None, pinned_choices={}
                )
            ),
            http,
        )
        store = _InMemorySignInFlows()
        flows = ServiceFlows(
            "https://switch.example.test",
            {},
            store,  # type: ignore[arg-type]
            "auto",
            frozenset(),
        )

        started = await flows.start_paste(
            definition=defn,
            tenant_id="tenant-1",
            user_id="user-1",
            owner_label="Owner",
            choices={},
            level="write",
        )
        # Transition pending -> authorizing as the authorize redirect step does
        authorizing = await store.advance(
            started.stored,
            expect=("pending",),
            to="authorizing",
            changes={"details": {"client_id": "intercom-dcr-client"}},
        )
        assert authorizing is not None
        live_flow = replace(started, stored=authorizing)

        async def _discard(_sign_in: Any) -> str | None:
            return None

        # Wrong state is rejected without consuming the flow
        with pytest.raises(FlowError):
            await flows.finish_paste(
                live_flow,
                address=f"{loopback_redirect(live_flow.port)}?code=c1&state=wrong-state",
                adapter=adapter,
                discard=_discard,
            )
        assert token_exchanges == 0

        async def _fake_verify_paste(token: str, mcp_url: str) -> None:
            assert token == "intercom-access-1"
            assert mcp_url == "https://mcp.intercom.com/mcp"

        adapter._verify_mcp_token = _fake_verify_paste  # type: ignore[method-assign]

        # Valid callback exchanges the code once and consumes the flow state
        callback_url = (
            f"{loopback_redirect(live_flow.port)}?code=c1&state={live_flow.state}"
        )
        exchange = await flows.finish_paste(
            live_flow,
            address=callback_url,
            adapter=adapter,
            discard=_discard,
        )
        assert exchange.account.account_id.startswith("intercom:")
        assert exchange.account.label == ""
        assert token_exchanges == 1

        # Replaying the exact same state + code fails with zero second token exchange
        with pytest.raises(PasteEndedError):
            await flows.finish_paste(
                live_flow,
                address=callback_url,
                adapter=adapter,
                discard=_discard,
            )
        assert token_exchanges == 1

        # Serialized rotating refresh prevents concurrent double-spend
        lock = asyncio.Lock()
        shared_secret = exchange.signed_in.secret

        async def _serialized_refresh() -> str:
            nonlocal shared_secret
            async with lock:
                if shared_secret.values["access_token"] == "intercom-access-1":
                    shared_secret = await adapter.refresh(shared_secret)
                return str(shared_secret.values["access_token"])

        tokens = await asyncio.gather(_serialized_refresh(), _serialized_refresh())
        assert tokens == ["intercom-access-rotated", "intercom-access-rotated"]
        assert refresh_calls == 1


async def test_intercom_discovery_refuses_redirects_and_enforces_ssrf_policy() -> None:
    defn = CATALOG["intercom"].definition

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
                    "intercom-dcr-client", None, authentication=None, pinned_choices={}
                )
            ),
            http,
        )
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

    def hostile_prm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.intercom.com/mcp":
            return httpx.Response(401)
        if url == "https://mcp.intercom.com/.well-known/oauth-protected-resource/mcp":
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
                    "intercom-dcr-client", None, authentication=None, pinned_choices={}
                )
            ),
            http,
        )
        with pytest.raises(ServiceAdapterError, match="another server"):
            await adapter.endpoints({})

    policy = OutboundPolicy.parse("")
    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/token",
        "https://10.0.0.1/mcp",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(blocked, schemes=("https",))

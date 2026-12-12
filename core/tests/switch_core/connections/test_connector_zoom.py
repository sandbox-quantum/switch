"""Layer 2 catalog, PRM discovery, PKCE S256, Basic auth, rotating refresh, state replay, revocation, and SSRF tests for Zoom."""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest

from switch_core.connections.adapters import (
    ConnectionNotRevocable,
    ReauthorizationRequiredError,
    ServiceAdapterError,
)
from switch_core.connections.adapters.oauth import (
    OAuthAdapter,
    OAuthClientCredentials,
    StaticClient,
)
from switch_core.connections.broker import ServiceBroker, ServiceError
from switch_core.connections.flows import FlowError, ServiceFlows, connect_levels
from switch_core.connections.loader import CATALOG, SKILL_FORBIDDEN
from switch_core.connections.sign_in_flows import FlowUsedError, StoredFlow, digest
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.feature_flags import EXPERIMENTAL_CONNECTORS
from switch_core.keys import Keyring, MasterKey
from switch_core.outbound import OutboundPolicy, OutboundURLRefused


def _broker(flag_on: bool) -> ServiceBroker:
    keyring = Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-zoom-tests!!"),),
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


def _expected_basic(client_id: str, client_secret: str) -> str:
    pair = f"{quote(client_id, safe='')}:{quote(client_secret, safe='')}".encode()
    return f"Basic {base64.b64encode(pair).decode()}"


def test_zoom_catalog_gating_scopes_and_skill() -> None:
    entry = CATALOG["zoom"]
    defn = entry.definition
    assert defn.enabled is True
    assert defn.feature_flag == EXPERIMENTAL_CONNECTORS
    assert defn.adapter == "oauth"
    assert defn.auth.refresh == "rotating"
    assert defn.auth.oauth is not None
    assert defn.auth.oauth.registration == "static"
    assert defn.auth.oauth.client_settings == "ZOOM"
    assert defn.auth.oauth.redirect == ["core"]
    assert defn.auth.oauth.revocation_url is None
    assert defn.auth.oauth.revocation_discovered is False
    assert defn.auth.oauth.remove_access is not None
    assert "https://marketplace.zoom.us/user/installed" in defn.auth.oauth.remove_access
    assert defn.token is not None
    assert (defn.token.kind, defn.token.max_lifetime) == ("pass_through", 3600)
    assert defn.mcp is not None
    assert [(s.name, s.url) for s in defn.mcp.servers] == [
        ("zoom", "https://mcp.zoom.us/mcp/zoom/streamable")
    ]
    assert defn.pick_level_at_connect is False
    assert connect_levels(defn) == ["write"]
    assert defn.tools is not None and defn.tools.mode == "classified"
    assert (
        defn.classify_tool(
            "meeting_create", read_only_hint=False, destructive_hint=True
        )
        == "write"
    )
    assert (
        defn.classify_tool(
            "meeting_update", read_only_hint=False, destructive_hint=True
        )
        == "destructive"
    )
    for blocked in ("capabilities_invoke_write", "create_new_file_with_markdown"):
        assert (
            defn.classify_tool(blocked, read_only_hint=True, destructive_hint=False)
            is None
        )

    assert defn.access is not None
    assert defn.access.read is not None and defn.access.write is not None
    read_scopes = set(defn.access.read.scopes or [])
    write_scopes = set(defn.access.write.scopes or [])
    assert read_scopes == write_scopes
    assert "user:read:user" in read_scopes

    for forbidden in (
        "meeting:delete:meeting",
        "meeting:update:in_meeting_controls",
        "docs:delete:collaborator",
        "agentic_search:read:search",
        "agentic_search:read:ask",
        "workflow:read:definition",
        "workflow:read:list_definitions",
        "workflow:write:definition",
    ):
        assert forbidden not in write_scopes
    for scope in write_scopes:
        assert not scope.endswith(":admin")
        assert not scope.startswith(("user:write:", "account:", "billing:"))

    skill = entry.skill_files["SKILL.md"]
    assert skill.startswith("---\nname: zoom\n")
    for phrase in SKILL_FORBIDDEN:
        assert phrase.lower() not in skill.lower()

    broker_off = _broker(False)
    assert broker_off.is_enabled("zoom") is False
    with pytest.raises(ServiceError) as exc:
        broker_off._entry("zoom")
    assert exc.value.status_code == 404

    broker_on = _broker(True)
    assert broker_on.is_enabled("zoom") is True
    assert broker_on.is_experimental("zoom") is True


async def test_zoom_prm_discovery_basic_auth_pkce_levels_identity_rotation_and_revocation() -> (
    None
):
    defn = CATALOG["zoom"].definition
    assert defn.access is not None
    assert defn.access.read is not None and defn.access.write is not None
    read_scopes = list(defn.access.read.scopes or [])
    write_scopes = list(defn.access.write.scopes or [])

    client_id = "zoom-client-id"
    client_secret = "zoom-client-secret"
    expected_auth = _expected_basic(client_id, client_secret)

    seen_prm_urls: list[str] = []
    revoked_tokens: list[tuple[str, str]] = []
    active_refresh_tokens = {"zoom-refresh-1"}
    rotation_counter = 1

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal rotation_counter
        url = str(request.url)
        if (
            url == "https://mcp.zoom.us/mcp/zoom/streamable"
            and request.method == "POST"
        ):
            return httpx.Response(401, headers={"WWW-Authenticate": "Bearer"})
        if (
            url
            == "https://mcp.zoom.us/.well-known/oauth-protected-resource/mcp/zoom/streamable"
        ):
            seen_prm_urls.append(url)
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.zoom.us/mcp/zoom/streamable",
                    "authorization_servers": ["https://zoom.us"],
                },
            )
        if url == "https://zoom.us/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://zoom.us",
                    "authorization_endpoint": "https://zoom.us/oauth/authorize",
                    "token_endpoint": "https://zoom.us/oauth/token",
                    "revocation_endpoint": None,
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                },
            )
        if url == "https://zoom.us/oauth/token":
            assert request.headers.get("authorization") == expected_auth
            body = parse_qs(request.content.decode())
            # Secret must go via HTTP Basic, never form body.
            assert "client_secret" not in body
            if body.get("grant_type") == ["authorization_code"]:
                assert body.get("code_verifier") == ["zoom-verifier"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "zoom-access-1",
                        "refresh_token": "zoom-refresh-1",
                        "token_type": "bearer",
                        "expires_in": 3599,
                        "scope": " ".join(read_scopes),
                    },
                )
            if body.get("grant_type") == ["refresh_token"]:
                presented = (body.get("refresh_token") or [""])[0]
                if presented not in active_refresh_tokens:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                # Single-use strict rotation: consume immediately.
                active_refresh_tokens.remove(presented)
                rotation_counter += 1
                next_refresh = f"zoom-refresh-{rotation_counter}"
                active_refresh_tokens.add(next_refresh)
                return httpx.Response(
                    200,
                    json={
                        "access_token": f"zoom-access-{rotation_counter}",
                        "refresh_token": next_refresh,
                        "token_type": "bearer",
                        "expires_in": 3599,
                        "scope": " ".join(read_scopes),
                    },
                )
        if url == "https://api.zoom.us/v2/users/me":
            assert request.headers.get("authorization") == "Bearer zoom-access-1"
            return httpx.Response(
                200,
                json={
                    "id": "zUser_abc123",
                    "email": "host@example.test",
                    "first_name": "Ada",
                },
            )
        if url == "https://zoom.us/oauth/revoke":
            assert request.headers.get("authorization") == expected_auth
            body = parse_qs(request.content.decode())
            assert "client_secret" not in body
            token = (body.get("token") or [""])[0]
            hint = (body.get("token_type_hint") or [""])[0]
            revoked_tokens.append((token, hint))
            return httpx.Response(200, json={"status": "success"})
        return httpx.Response(404)

    callback_uri = (
        "https://switch.example.test/gateway/service-connections/zoom/flows/callback"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StaticClient(
            OAuthClientCredentials(
                client_id,
                client_secret,
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)

        # Authorization URL carries PKCE S256 and Zoom's minimal app scopes
        write_url = await adapter.authorization_url(
            redirect_uri=callback_uri,
            state="zoom-state-write",
            code_challenge="zoom-challenge",
            scopes=write_scopes,
            choices={},
        )
        assert seen_prm_urls == [
            "https://mcp.zoom.us/.well-known/oauth-protected-resource/mcp/zoom/streamable"
        ]
        write_qs = parse_qs(urlsplit(write_url).query)
        assert write_qs["code_challenge_method"] == ["S256"]
        assert write_qs["code_challenge"] == ["zoom-challenge"]
        assert write_qs["state"] == ["zoom-state-write"]
        assert set(write_qs["scope"][0].split()) == set(write_scopes)
        assert "meeting:write:meeting" in write_qs["scope"][0].split()

        # Exchange code & identify via GET https://api.zoom.us/v2/users/me
        sign_in = await adapter.exchange_code(
            code="zoom-code",
            verifier="zoom-verifier",
            redirect_uri=callback_uri,
            scopes=write_scopes,
            choices={},
        )
        identity = await adapter.identify_sign_in(sign_in, {})
        assert identity.account_id == "zUser_abc123"
        assert identity.label == "host@example.test"

        # Rotating refresh: two concurrent callers racing the same single-use
        # refresh token -> exactly one rotates and one fails loudly with
        # ReauthorizationRequiredError (never silent).
        results = await asyncio.gather(
            adapter.refresh(sign_in.secret),
            adapter.refresh(sign_in.secret),
            return_exceptions=True,
        )
        succeeded = [r for r in results if not isinstance(r, BaseException)]
        failed = [r for r in results if isinstance(r, BaseException)]
        assert len(succeeded) == 1
        assert len(failed) == 1
        assert isinstance(failed[0], ReauthorizationRequiredError)

        rotated = succeeded[0]
        assert rotated.values["access_token"] == "zoom-access-2"
        assert rotated.values["refresh_token"] == "zoom-refresh-2"

        # Zoom does not support public/refresh-token revocation; disconnect raises
        # ConnectionNotRevocable with remove_access guidance cleanly.
        with pytest.raises(ConnectionNotRevocable):
            await adapter.revoke_connection(rotated, "oauth")
        assert revoked_tokens == []


async def test_zoom_state_replay_is_rejected() -> None:
    defn = CATALOG["zoom"].definition
    seen_states: set[str] = set()

    class _SingleUseFlows:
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
            details: dict[str, Any],
            completion_secret: str,
        ) -> StoredFlow:
            if state in seen_states:
                raise FlowUsedError()
            seen_states.add(state)
            return StoredFlow(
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
                details=details,
                verifier="pkce-verifier",
                completion_secret_hash=digest(completion_secret),
                browser_nonce_hash=None,
                result=None,
                account_label=None,
                error=None,
                warning=None,
            )

    flows = ServiceFlows(
        public_url="https://switch.example.test",
        redirects={},
        flows=_SingleUseFlows(),  # type: ignore[arg-type]
        manual_sign_in="auto",
        apps_in_review=frozenset(),
    )
    first = await flows.start(
        definition=defn,
        tenant_id="tenant-1",
        user_id="user-1",
        state="zoom-one-time-state",
        port=0,
        completion_secret="secret-1",
        owner_label="Ada",
        choices={},
        level="write",
    )
    assert first.stored.details["consent"] == "write"

    with pytest.raises(FlowError, match="already been used"):
        await flows.start(
            definition=defn,
            tenant_id="tenant-1",
            user_id="user-1",
            state="zoom-one-time-state",
            port=0,
            completion_secret="secret-2",
            owner_label="Ada",
            choices={},
            level="write",
        )


async def test_zoom_discovery_refuses_redirects_and_ssrf_targets() -> None:
    defn = CATALOG["zoom"].definition

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/evil"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler)
    ) as http:
        client = StaticClient(
            OAuthClientCredentials(
                "zoom-client-id",
                "zoom-client-secret",
                authentication=None,
                pinned_choices={},
            )
        )
        adapter = OAuthAdapter(defn, client, http)
        with pytest.raises(ServiceAdapterError):
            await adapter.endpoints({})

    policy = OutboundPolicy.parse("")
    for blocked in (
        "http://127.0.0.1:8080/evil",
        "http://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/mcp/zoom/streamable",
    ):
        with pytest.raises(OutboundURLRefused):
            await policy.check_url(blocked, schemes=("https",))

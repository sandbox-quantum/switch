"""Tests for OAuth Client ID Metadata Document (MCP CIMD) support."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switch_core.connections.adapters import ServiceAdapterError
from switch_core.connections.adapters.oauth import (
    AuthorizationEndpoints,
    OAuthAdapter,
)
from switch_core.connections.broker import ServiceBroker
from switch_core.connections.flows import ServiceFlows
from switch_core.connections.loader import (
    Connection,
    ConnectionDefinition,
)
from switch_core.connections.oauth_clients import (
    CimdClient,
    cimd_client_id,
    cimd_document,
    is_https_url,
)
from switch_core.connections.registry import ClientRegistration, build_adapter
from switch_core.connections.sign_in_flows import SignInFlows
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.gateway.dependencies import get_config
from switch_core.gateway.service_connections import router as service_connections_router
from switch_core.keys import Keyring, MasterKey


def _keyring() -> Keyring:
    return Keyring(
        keys=(MasterKey("k1", b"test-secret-key-for-cimd-tests!!"),),
        legacy_secret=None,
    )


CIMD_YAML = """
slug: acme
name: Acme
category: Deployment
description: Build and deploy on Acme.
enabled: true
adapter: oauth
access:
  unscoped: true
  read:
    scopes: []
  write:
    scopes: []
tools:
  mode: classified
  destructive:
    - delete_project
  never: []
auth:
  type: oauth
  oauth:
    registration: cimd
    redirect: [core, loopback]
    revocation_discovered: true
  refresh: rotating
  identity:
    url: https://api.acme.test/v1/user
    account_id: id
    label: email
token:
  kind: pass_through
  max_lifetime: 3600
mcp:
  servers:
    - name: acme
      url: https://mcp.acme.test
"""


def _definition(overrides: dict[str, Any] | None = None) -> ConnectionDefinition:
    import yaml

    raw = yaml.safe_load(CIMD_YAML)
    if overrides:
        for key, value in overrides.items():
            parts = key.split(".")
            target = raw
            for part in parts[:-1]:
                target = target[part]
            if value is None:
                target.pop(parts[-1], None)
            else:
                target[parts[-1]] = value
    return ConnectionDefinition.model_validate(raw)


def _connection(overrides: dict[str, Any] | None = None) -> Connection:
    return Connection(
        definition=_definition(overrides),
        skill_files={"SKILL.md": "---\nname: acme\ndescription: Acme\n---\nUse Acme."},
    )


def _registration(public_url: str | None) -> ClientRegistration:
    return ClientRegistration(
        session_factory=None,  # type: ignore[arg-type]
        keyring=_keyring(),
        public_url=public_url,
        server_name="switch.example.test",
    )


# ── Schema validation ────────────────────────────────────────────────────────


def test_loader_accepts_cimd_registration() -> None:
    defn = _definition()
    assert defn.auth.oauth is not None
    assert defn.auth.oauth.registration == "cimd"


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"auth.oauth.client_settings": "ACME"}, "client_settings"),
        (
            {
                "auth.oauth.authorization_url": "https://auth.acme.test/authorize",
                "auth.oauth.token_url": "https://auth.acme.test/token",
                "auth.oauth.revocation_discovered": False,
                "auth.oauth.revocation_url": "https://auth.acme.test/revoke",
            },
            "discovers its endpoints",
        ),
        ({"auth.oauth.unchecked": "Check redirect URI."}, "unchecked"),
        (
            {"auth.oauth.introspection_url": "https://auth.acme.test/introspect"},
            "introspection_url",
        ),
        (
            {
                "mcp": None,
                "tools": {"mode": "pass_through"},
            },
            "needs mcp or cli",
        ),
    ],
)
def test_loader_rejects_invalid_cimd_combinations(
    overrides: dict[str, Any], match: str
) -> None:
    with pytest.raises(Exception, match=match):
        _definition(overrides)


# ── Helpers & CimdClient ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://switch.example.com", True),
        ("https://switch.example.com:8443", True),
        ("http://localhost:5173", False),
        ("http://127.0.0.1:8000", False),
        ("https://user:pass@switch.example.com", False),
        ("", False),
        (None, False),
    ],
)
def test_is_https_url(url: str | None, expected: bool) -> None:
    assert is_https_url(url) is expected


def test_cimd_document_uses_only_config_values() -> None:
    doc = cimd_document(
        public_url="https://switch.example.com/",
        server_name="ignored-when-host-present",
        service="acme",
        modes=["core", "loopback"],
        loopback_ports=None,
    )
    assert doc == {
        "client_id": "https://switch.example.com/gateway/service-connections/acme/client-metadata.json",
        "client_name": "Switch (switch.example.com)",
        "client_uri": "https://switch.example.com",
        "redirect_uris": [
            "http://127.0.0.1/switch-services/callback",
            "https://switch.example.com/gateway/service-connections/acme/flows/callback",
        ],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


async def test_cimd_client_requires_advertised_support() -> None:
    client = CimdClient(
        service="acme",
        name="Acme",
        client_id=cimd_client_id("https://switch.example.com", "acme"),
    )
    unsupported = AuthorizationEndpoints(
        authorization="https://auth.acme.test/authorize",
        token="https://auth.acme.test/token",
        registration=None,
        revocation=None,
        introspection=None,
        resource="https://mcp.acme.test",
        client_authentication="client_secret_post",
        cimd_supported=False,
    )
    with pytest.raises(
        ServiceAdapterError, match="client_id_metadata_document_supported"
    ):
        await client.credentials(unsupported, "")

    supported = AuthorizationEndpoints(
        authorization="https://auth.acme.test/authorize",
        token="https://auth.acme.test/token",
        registration=None,
        revocation=None,
        introspection=None,
        resource="https://mcp.acme.test",
        client_authentication="client_secret_post",
        cimd_supported=True,
    )
    creds = await client.credentials(supported, "")
    assert creds.client_id == (
        "https://switch.example.com/gateway/service-connections/acme/client-metadata.json"
    )
    assert creds.client_secret is None
    assert creds.authentication is None
    assert creds.pinned_choices == {}


# ── Registry, broker availability, and web_ready ─────────────────────────────


def test_build_adapter_handles_cimd_public_url_states() -> None:
    defn = _definition()
    http = httpx.AsyncClient()
    assert (
        build_adapter(
            "acme",
            defn,
            github_app=None,
            oauth_client=None,
            http=http,
            registration=_registration(None),
        )
        is None
    )
    assert (
        build_adapter(
            "acme",
            defn,
            github_app=None,
            oauth_client=None,
            http=http,
            registration=_registration("http://localhost:5173"),
        )
        is None
    )
    adapter = build_adapter(
        "acme",
        defn,
        github_app=None,
        oauth_client=None,
        http=http,
        registration=_registration("https://switch.example.com"),
    )
    assert isinstance(adapter, OAuthAdapter)
    assert adapter.current_client_id({}) == (
        "https://switch.example.com/gateway/service-connections/acme/client-metadata.json"
    )


def test_broker_reports_clear_unavailability_for_cimd_without_https() -> None:
    entry = _connection()
    for public_url, expected_code in [
        (None, "needs_public_url"),
        ("http://localhost:5173", "needs_https"),
    ]:
        broker = ServiceBroker(
            session_factory=None,  # type: ignore[arg-type]
            keyring=_keyring(),
            catalog={"acme": entry},
            adapters={},
            organization_apps=None,
            disabled={},
            store=ServiceConnectionStore(),
            token_retention=timedelta(days=30),
            workspace_services=None,
            workspace_gate=False,
            public_url=public_url,
            allow_non_expiring_keys=False,
        )
        flows = ServiceFlows(
            public_url=public_url,
            redirects={},
            flows=SignInFlows(None, _keyring()),  # type: ignore[arg-type]
            manual_sign_in="auto",
            apps_in_review=frozenset(),
        )
        assert flows.web_ready(entry.definition) is False
        unavailable = broker._unavailable(
            "acme",
            type("_C", (), {"adapter": None, "problem": None, "source": "server"})(),  # type: ignore[arg-type]
        )
        assert unavailable is not None
        assert unavailable.code == expected_code


# ── Full mocked CIMD OAuth + PKCE + refresh + revoke lifecycle ───────────────


async def test_cimd_oauth_lifecycle_end_to_end() -> None:
    defn = _definition()
    public_url = "https://switch.example.com"
    expected_client_id = cimd_client_id(public_url, "acme")
    redirect_uri = f"{public_url}/gateway/service-connections/acme/flows/callback"
    captured_token_forms: list[dict[str, list[str]]] = []
    captured_revokes: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == "https://mcp.acme.test":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer resource_metadata="https://mcp.acme.test/.well-known/oauth-protected-resource"'
                    )
                },
            )
        if url == "https://mcp.acme.test/.well-known/oauth-protected-resource":
            return httpx.Response(
                200,
                json={
                    "resource": "https://mcp.acme.test",
                    "authorization_servers": ["https://auth.acme.test"],
                },
            )
        if url == "https://auth.acme.test/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://auth.acme.test",
                    "authorization_endpoint": "https://auth.acme.test/authorize",
                    "token_endpoint": "https://auth.acme.test/token",
                    "revocation_endpoint": "https://auth.acme.test/revoke",
                    "code_challenge_methods_supported": ["S256"],
                    "client_id_metadata_document_supported": True,
                },
            )
        if request.method == "POST" and url == "https://auth.acme.test/token":
            form = parse_qs(request.content.decode())
            captured_token_forms.append(form)
            assert form["client_id"] == [expected_client_id]
            assert "client_secret" not in form
            if form["grant_type"] == ["authorization_code"]:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "acme_at_1",
                        "refresh_token": "acme_rt_1",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    },
                )
            if form["grant_type"] == ["refresh_token"]:
                assert form["refresh_token"] == ["acme_rt_1"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "acme_at_2",
                        "refresh_token": "acme_rt_2",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    },
                )
        if request.method == "GET" and url == "https://api.acme.test/v1/user":
            assert request.headers["Authorization"] == "Bearer acme_at_1"
            return httpx.Response(200, json={"id": "usr_42", "email": "dev@acme.test"})
        if request.method == "POST" and url == "https://auth.acme.test/revoke":
            form = parse_qs(request.content.decode())
            captured_revokes.append(form)
            assert form["client_id"] == [expected_client_id]
            assert "client_secret" not in form
            return httpx.Response(200)
        raise AssertionError(f"Unexpected request: {request.method} {url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = build_adapter(
            "acme",
            defn,
            github_app=None,
            oauth_client=None,
            http=http,
            registration=_registration(public_url),
        )
        assert isinstance(adapter, OAuthAdapter)
        verifier = "v" * 64
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        auth_url = await adapter.authorization_url(
            state="state-123",
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            scopes=[],
            choices={},
        )
        assert await adapter.client_id({}) == expected_client_id
        params = parse_qs(urlsplit(auth_url).query)
        assert params["client_id"] == [expected_client_id]
        assert params["code_challenge"] == [challenge]
        assert params["code_challenge_method"] == ["S256"]
        assert params["redirect_uri"] == [redirect_uri]

        sign_in = await adapter.exchange_code(
            code="auth-code-1",
            redirect_uri=redirect_uri,
            verifier=verifier,
            scopes=[],
            choices={},
        )
        assert sign_in.client_id == expected_client_id
        identity = await adapter.identify_sign_in(sign_in, {})
        assert identity.account_id == "usr_42"
        assert identity.label == "dev@acme.test"

        refreshed = await adapter.refresh(sign_in.secret)
        assert refreshed.values["access_token"] == "acme_at_2"
        assert refreshed.values["refresh_token"] == "acme_rt_2"

        assert await adapter.revoke_connection(refreshed, "oauth") is True
        assert len(captured_token_forms) == 2
        assert len(captured_revokes) == 1
        assert captured_revokes[0]["token"] == ["acme_rt_2"]


# ── Gateway metadata endpoint security tests ─────────────────────────────────


@dataclass(frozen=True)
class _FakeConfig:
    id_server_name: str = "switch-local"


def _metadata_client(
    *,
    public_url: str | None,
    feature_flags: dict[str, bool] | None = None,
    disabled: dict[str, str] | None = None,
    overrides: dict[str, Any] | None = None,
) -> TestClient:
    app = FastAPI()
    app.include_router(service_connections_router, prefix="/gateway")
    cimd_entry = _connection(overrides)
    dynamic_entry = _connection({"slug": "dyn", "auth.oauth.registration": "dynamic"})
    broker = ServiceBroker(
        session_factory=None,  # type: ignore[arg-type]
        keyring=_keyring(),
        catalog={"acme": cimd_entry, "dyn": dynamic_entry},
        adapters={},
        organization_apps=None,
        disabled=disabled or {},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=30),
        workspace_services=None,
        workspace_gate=False,
        public_url=public_url,
        allow_non_expiring_keys=False,
        feature_flags=feature_flags or {},
    )
    app.state.service_broker = broker
    app.state.service_flows = ServiceFlows(
        public_url=public_url,
        redirects={},
        flows=SignInFlows(None, _keyring()),  # type: ignore[arg-type]
        manual_sign_in="auto",
        apps_in_review=frozenset(),
    )
    app.dependency_overrides[get_config] = lambda: _FakeConfig()
    return TestClient(app)


def test_metadata_endpoint_serves_static_config_json_and_ignores_host_header() -> None:
    client = _metadata_client(public_url="https://switch.example.com")
    resp = client.get(
        "/gateway/service-connections/acme/client-metadata.json",
        headers={
            "Host": "evil.attacker.test",
            "X-Forwarded-Host": "evil.attacker.test",
            "X-Forwarded-Proto": "http",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "public, max-age=300"
    body = resp.json()
    assert body["client_id"] == (
        "https://switch.example.com/gateway/service-connections/acme/client-metadata.json"
    )
    assert body["client_uri"] == "https://switch.example.com"
    assert "evil.attacker.test" not in json.dumps(body)
    assert body["token_endpoint_auth_method"] == "none"


def test_metadata_endpoint_returns_404_when_gated_or_ineligible() -> None:
    # Feature-flag off -> 404
    client_flag_off = _metadata_client(
        public_url="https://switch.example.com",
        feature_flags={"experimental_connectors": False},
        overrides={"feature_flag": "experimental_connectors"},
    )
    assert (
        client_flag_off.get(
            "/gateway/service-connections/acme/client-metadata.json"
        ).status_code
        == 404
    )

    # Feature-flag on -> 200
    client_flag_on = _metadata_client(
        public_url="https://switch.example.com",
        feature_flags={"experimental_connectors": True},
        overrides={"feature_flag": "experimental_connectors"},
    )
    assert (
        client_flag_on.get(
            "/gateway/service-connections/acme/client-metadata.json"
        ).status_code
        == 200
    )

    # Non-CIMD (dynamic) -> 404; unknown service -> 404
    assert (
        client_flag_on.get(
            "/gateway/service-connections/dyn/client-metadata.json"
        ).status_code
        == 404
    )
    assert (
        client_flag_on.get(
            "/gateway/service-connections/nope/client-metadata.json"
        ).status_code
        == 404
    )

    # Switched off via DISABLED_SERVICES -> 404
    client_disabled = _metadata_client(
        public_url="https://switch.example.com",
        disabled={"acme": "Maintenance"},
    )
    assert (
        client_disabled.get(
            "/gateway/service-connections/acme/client-metadata.json"
        ).status_code
        == 404
    )

    # Plain HTTP or unset GATEWAY_PUBLIC_URL -> 404
    for bad_url in (None, "http://localhost:5173"):
        client_bad_url = _metadata_client(public_url=bad_url)
        assert (
            client_bad_url.get(
                "/gateway/service-connections/acme/client-metadata.json"
            ).status_code
            == 404
        )

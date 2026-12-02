"""A stand-in for Amplitude's MCP sign-in, in each of its regions.

Built from the metadata Amplitude publishes; the parts no sign-in has
measured yet are switches, so a test can pin what Switch does either way:

- Each region (`amplitude.com`, `eu.amplitude.com`) is an Amplitude of its
  own: its own accounts, MCP server and authorization server, and none
  knows another's clients or tokens.
- The MCP server at `https://mcp.<region>/mcp` answers a request without a
  token 401, naming its resource metadata (RFC 9728), which names the MCP
  host as the authorization server. That server's metadata (RFC 8414) is at
  `/.well-known/oauth-authorization-server` on the MCP host, with
  `/authorize`, `/token`, `/register` and `/revoke` there too.
- A client registers itself (PKCE S256); the scopes are `all:read`,
  `all:write` and `offline_access`.
- `/v1/context` on `developer-api.<region>` names the principal: the login
  and its organization. Whether it takes a token issued for the MCP server
  is not measured (`context_takes_mcp_tokens`).
- Not measured either: the access token's lifetime (`lifetime`), whether a
  refresh rotates the refresh token (`rotating`), and whether a public
  client may revoke (`revocation_needs_secret`: the metadata lists only
  `client_secret_post` for revocation).
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from tests.switch_core.connections.fake_vendor import s256

REGIONS = ("amplitude.com", "eu.amplitude.com")
SCOPES = ["all:read", "all:write", "offline_access"]


def _json(
    status: int, body: Any, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


@dataclass
class _Code:
    client_id: str
    redirect_uri: str
    challenge: str
    scopes: list[str]


class FakeAmplitudeRegion:
    """Amplitude in one region."""

    def __init__(self, region: str) -> None:
        self.region = region
        self.origin = f"https://mcp.{region}"
        self.mcp_url = f"{self.origin}/mcp"
        self.context_url = f"https://developer-api.{region}/v1/context"
        self.org_id = f"org-in-{region}"
        self.login_id = "ada@example.test"
        self.lifetime = 3600
        self.rotating = True
        self.context_takes_mcp_tokens = True
        self.revocation_needs_secret = False
        # Registered clients, by id, with the redirects each listed.
        self.clients: dict[str, list[str]] = {}
        self.registrations: list[dict[str, Any]] = []
        self.authorizations: list[dict[str, str]] = []
        self.token_requests: list[dict[str, str]] = []
        self.revocations: list[dict[str, str]] = []
        self.codes: dict[str, _Code] = {}
        self.live_access: dict[str, list[str]] = {}
        self.live_refresh: dict[str, tuple[str, list[str]]] = {}
        self.paths: list[str] = []

    @property
    def metadata(self) -> dict[str, Any]:
        return {
            "issuer": self.origin,
            "authorization_endpoint": f"{self.origin}/authorize",
            "token_endpoint": f"{self.origin}/token",
            "revocation_endpoint": f"{self.origin}/revoke",
            "registration_endpoint": f"{self.origin}/register",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
            "revocation_endpoint_auth_methods_supported": ["client_secret_post"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "scopes_supported": SCOPES,
        }

    # ── The person, in their browser ─────────────────────────────────────────

    def authorize(self, url: str) -> str:
        """Consent at `url`; the redirect the browser is sent back to."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == (
            f"{self.origin}/authorize"
        )
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        assert query["response_type"] == "code"
        assert query["code_challenge_method"] == "S256"
        assert query["client_id"] in self.clients
        assert set(query["scope"].split()) <= set(SCOPES)
        self.authorizations.append(query)
        redirect = query["redirect_uri"]
        assert redirect in self.clients[query["client_id"]]
        code = secrets.token_urlsafe(24)
        self.codes[code] = _Code(
            client_id=query["client_id"],
            redirect_uri=redirect,
            challenge=query["code_challenge"],
            scopes=query["scope"].split(),
        )
        return f"{redirect}?" + urlencode({"code": code, "state": query["state"]})

    # ── HTTP ─────────────────────────────────────────────────────────────────

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        where = f"{url.scheme}://{url.host}{url.path}"
        self.paths.append(where)
        if where == f"{self.origin}/.well-known/oauth-protected-resource/mcp":
            return _json(
                200,
                {
                    "resource": self.mcp_url,
                    "authorization_servers": [self.origin],
                    "scopes_supported": ["all:read", "all:write"],
                },
            )
        if where == f"{self.origin}/.well-known/oauth-authorization-server":
            return _json(200, self.metadata)
        if where == self.mcp_url and request.method == "POST":
            if self._bearer(request) is None:
                return _json(
                    401,
                    {"error": "invalid_token"},
                    {
                        "WWW-Authenticate": 'Bearer resource_metadata="'
                        f'{self.origin}/.well-known/oauth-protected-resource/mcp"'
                    },
                )
            message = json.loads(request.content)
            return _json(200, {"jsonrpc": "2.0", "id": message.get("id"), "result": {}})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if where == f"{self.origin}/register" and request.method == "POST":
            return self._register(json.loads(request.content))
        if where == f"{self.origin}/token" and request.method == "POST":
            return self._token(form)
        if where == f"{self.origin}/revoke" and request.method == "POST":
            return self._revoke(form)
        if where == self.context_url and request.method == "GET":
            if not self.context_takes_mcp_tokens or self._bearer(request) is None:
                return _json(401, {"error": "unauthorized"})
            return _json(
                200,
                {
                    "data": {
                        "object": "context",
                        "principal": {
                            "object": "principal",
                            "login_id": self.login_id,
                            "org_id": self.org_id,
                            "org_name": "Example Org",
                            "auth_type": "oauth",
                            "scopes": self._bearer(request),
                        },
                        "org": {
                            "object": "org",
                            "id": self.org_id,
                            "name": "Example Org",
                        },
                    }
                },
            )
        return _json(404, {"error": "not_found"})

    def _bearer(self, request: httpx.Request) -> list[str] | None:
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return None
        return self.live_access.get(header.removeprefix("Bearer "))

    def _register(self, body: dict[str, Any]) -> httpx.Response:
        self.registrations.append(body)
        client_id = f"synthetic-client-{len(self.registrations)}-in-{self.region}"
        self.clients[client_id] = list(body.get("redirect_uris", []))
        return _json(
            201,
            {
                "client_id": client_id,
                "redirect_uris": self.clients[client_id],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )

    def _mint(self, scopes: list[str], refresh: str) -> dict[str, Any]:
        access = f"synthetic_amp_access_{secrets.token_hex(8)}"
        self.live_access[access] = scopes
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": self.lifetime,
            "refresh_token": refresh,
            "scope": " ".join(scopes),
        }

    def _token(self, form: dict[str, str]) -> httpx.Response:
        self.token_requests.append(form)
        client_id = form.get("client_id", "")
        if client_id not in self.clients:
            return _json(401, {"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            pending = self.codes.pop(form.get("code", ""), None)
            if (
                pending is None
                or pending.client_id != client_id
                or pending.redirect_uri != form.get("redirect_uri")
                or pending.challenge != s256(form.get("code_verifier", ""))
            ):
                return _json(400, {"error": "invalid_grant"})
            refresh = f"synthetic_amp_refresh_{secrets.token_hex(8)}"
            self.live_refresh[refresh] = (client_id, pending.scopes)
            return _json(200, self._mint(pending.scopes, refresh))
        if form.get("grant_type") == "refresh_token":
            refresh = form.get("refresh_token", "")
            held = self.live_refresh.get(refresh)
            if held is None or held[0] != client_id:
                return _json(400, {"error": "invalid_grant"})
            if self.rotating:
                del self.live_refresh[refresh]
                refresh = f"synthetic_amp_refresh_{secrets.token_hex(8)}"
                self.live_refresh[refresh] = held
            return _json(200, self._mint(held[1], refresh))
        return _json(400, {"error": "unsupported_grant_type"})

    def _revoke(self, form: dict[str, str]) -> httpx.Response:
        self.revocations.append(form)
        if form.get("client_id") not in self.clients:
            return _json(401, {"error": "invalid_client"})
        if self.revocation_needs_secret and "client_secret" not in form:
            return _json(401, {"error": "invalid_client"})
        held = self.live_refresh.pop(form.get("token", ""), None)
        if held is not None:
            self.live_access.clear()
        return httpx.Response(200)


class FakeAmplitude:
    """Amplitude in every region; a request goes to the region its host names."""

    def __init__(self) -> None:
        self.regions = {region: FakeAmplitudeRegion(region) for region in REGIONS}

    def __getitem__(self, region: str) -> FakeAmplitudeRegion:
        return self.regions[region]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def _at(self, host: str) -> FakeAmplitudeRegion:
        # The longest region a host names: `mcp.eu.amplitude.com` is in
        # `eu.amplitude.com`, not `amplitude.com`.
        named = [region for region in self.regions if host.endswith(f".{region}")]
        assert named, f"no Amplitude region serves {host}"
        return self.regions[max(named, key=len)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        return self._at(request.url.host).handle(request)

    def authorize(self, url: str) -> str:
        return self._at(urlsplit(url).hostname or "").authorize(url)

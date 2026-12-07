"""A stand-in for Marketo, as an httpx transport handler: each instance's
identity endpoint (`https://<munchkin>.mktorest.com/identity/oauth/token`)
and Adobe's one MCP server (`https://marketo-mcp.adobe.io/mcp`), as Adobe
documents them. Nothing here was measured against a real instance.

The identity endpoint mints for a known client credential, POSTed as a form,
and, as Marketo does, hands back the token it already minted, with what is
left of its hour. The MCP server takes a minted token as a bearer with the
Munchkin ID beside it: 401 for a token it does not know, 403 for an instance
not enabled for MCP.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from urllib.parse import parse_qs

import httpx

MUNCHKIN_ID = "123-ABC-456"
CLIENT_ID = "client-id-placeholder"
CLIENT_SECRET = "client-secret-placeholder"
API_USER = "api-user@example.com"
IDENTITY_HOST = f"{MUNCHKIN_ID.lower()}.mktorest.com"
MCP_URL = "https://marketo-mcp.adobe.io/mcp"


@dataclass
class FakeMarketo:
    # Munchkin IDs Adobe has turned MCP on for.
    mcp_enabled: set[str] = field(default_factory=lambda: {MUNCHKIN_ID})
    clients: dict[str, str] = field(default_factory=lambda: {CLIENT_ID: CLIENT_SECRET})
    # What is left of the current token's hour, as the next mint says.
    expires_in: int = 3599
    minted: int = 0
    token: str = "minted-token-0:ab"
    # Whether the MCP server takes a Marketo access token at all, the open
    # question a live instance must answer.
    takes_minted_tokens: bool = True
    # How the MCP server answers initialize: as JSON, or as an event stream.
    streams: bool = False
    # A server that refuses with a JSON-RPC error under HTTP 200.
    error_in_body: bool = False
    # A status the identity endpoint answers every mint with, in place of a token.
    identity_status: int | None = None
    # How the identity endpoint refuses an unknown client: 401, or an OAuth
    # error answer with 400 and invalid_client.
    refuses_with_400: bool = False
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == IDENTITY_HOST:
            return self._identity(request)
        if str(request.url) == MCP_URL:
            return self._mcp(request)
        return httpx.Response(404)

    def _identity(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or request.url.path != "/identity/oauth/token":
            return httpx.Response(404)
        if self.identity_status is not None:
            return httpx.Response(self.identity_status, json={"error": "busy"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("grant_type") != "client_credentials":
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        if self.clients.get(form.get("client_id", "")) != form.get("client_secret"):
            if self.refuses_with_400:
                return httpx.Response(400, json={"error": "invalid_client"})
            return httpx.Response(
                401,
                json={"error": "unauthorized", "error_description": "Bad client"},
            )
        self.minted += 1
        return httpx.Response(
            200,
            json={
                "access_token": self.token,
                "token_type": "bearer",
                "expires_in": self.expires_in,
                "scope": API_USER,
            },
        )

    def _mcp(self, request: httpx.Request) -> httpx.Response:
        if "X-Marketo-Client-Secret" in request.headers:
            return httpx.Response(400, json={"error": "unexpected secret"})
        bearer = request.headers.get("Authorization", "")
        if not self.takes_minted_tokens or bearer != f"Bearer {self.token}":
            return httpx.Response(
                401, json={"error": "Tenant credentials are required"}
            )
        if request.headers.get("X-Marketo-Munchkin-Id") not in self.mcp_enabled:
            return httpx.Response(403, json={"error": "MCP is not enabled"})
        body = json.loads(request.content)
        message: dict = {"jsonrpc": "2.0", "id": body.get("id")}
        if self.error_in_body:
            message["error"] = {"code": -32001, "message": "Unauthorized"}
        else:
            message["result"] = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "marketo", "version": "1"},
            }
        if self.streams:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"event: message\ndata: {json.dumps(message)}\n\n".encode(),
            )
        return httpx.Response(200, json=message)

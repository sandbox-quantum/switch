"""A stand-in for Marketo's identity endpoint, as an httpx transport handler
(`https://<munchkin>.mktorest.com/identity/oauth/token`), as Adobe documents
it. Nothing here was measured against a real instance.

It answers a known client credential, POSTed as a form, with an access token
and the API-only user's email as its scope, and an unknown one with 401.
"""

from __future__ import annotations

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
    clients: dict[str, str] = field(default_factory=lambda: {CLIENT_ID: CLIENT_SECRET})
    # A status the identity endpoint answers every call with, in place of a token.
    identity_status: int | None = None
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != IDENTITY_HOST:
            return httpx.Response(404)
        if request.method != "POST" or request.url.path != "/identity/oauth/token":
            return httpx.Response(404)
        if self.identity_status is not None:
            return httpx.Response(self.identity_status, json={"error": "busy"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("grant_type") != "client_credentials":
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        if self.clients.get(form.get("client_id", "")) != form.get("client_secret"):
            return httpx.Response(
                401, json={"error": "unauthorized", "error_description": "Bad client"}
            )
        return httpx.Response(
            200,
            json={
                "access_token": "dropped-token:ab",
                "token_type": "bearer",
                "expires_in": 3599,
                "scope": API_USER,
            },
        )

"""One shared Origin check for cookie-authenticated changes, and the
frame-blocking headers.

Switch web signs people in with the `switch_auth` cookie (`SameSite=Lax`).
Lax keeps the cookie off a cross-site POST, but not off one from a sibling
subdomain, which is the same site. So every POST, PUT, PATCH and DELETE that
carries the cookie passes only if:

1. `Origin` is present and is one of the server's own origins (`null` never
   is);
2. or there's no `Origin`, and `Referer`'s origin is one of them;
3. or there's neither, and no `Sec-Fetch-Site` either. Every current browser
   sends `Sec-Fetch-Site` on every request and `Origin` on every change, so a
   request with none of the three isn't a current browser's. That's how
   Switch Console's main process keeps working: Node's fetch sends the cookie
   with no Origin, Referer or Sec-Fetch-Site. Temporary: a browser without
   Fetch Metadata, sent to a cross-origin form with `no-referrer`, passes
   too.

   It is to become: or there's neither, and the request carries
   `X-Switch-Client`. A page on another origin can't add a custom header
   without a CORS preflight, which fails with no CORS, and a browser can't
   add one to a WebSocket handshake at all. Console sends
   `X-Switch-Client: console`, but no released Console did when this was
   written, so the switch waits for one that does (see `refusal_rule`).
   Console often reaches the server through an SSH forward, so it couldn't
   name the server's public origin instead.

A WebSocket handshake that carries the cookie follows the same three rules.

A cookie request is checked whatever else it carries, an `Authorization`
header included, so a bad or empty bearer can never carry it past the check.
Requests without the cookie (controllers, agents, the operator worker, the
provisioner) aren't checked: a browser can't attach their bearer to a
cross-origin request without a preflight, which fails with no CORS.

**Sign-in is checked even with no cookie**
(`SIGN_IN_PATHS`: password sign-in, sign-up, the OIDC exchange, and the
browser sign-in Switch Console hands over, its peek included), under the
same three rules, so a foreign page can't sign a browser into another
account. Rule 3 lets Console's main process sign in. Sign-out and
refresh carry the cookie, so they were already checked.

Anything else is a 403 with one fixed message and one WARN that names the
method and the rule, never the origin, the cookie or the body.

The server's own origins are those config names, built once at start
(`gateway_public_url`, `frontend_base_url`, the host browser sign-in returns
to, `gateway_extra_origins` for local development, and the server's loopback
addresses on its own port when it serves the dashboard itself; with none, the
server doesn't start), and the origin of each URL a plug-in installed in any workspace is
served at (`plugins/urls.py`), asked only when a request names an origin config
does not, and as fresh as that cache keeps it.
"""

from __future__ import annotations

import ipaddress
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

logger = logging.getLogger(__name__)

COOKIE = "switch_auth"
CHECKED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
REFUSAL = "This request didn't come from Switch."
# Sent by Switch Console on every gateway request (`client-header.ts`).
CLIENT_HEADER = "x-switch-client"
# Checked with or without the cookie: a browser has none yet when it signs in.
SIGN_IN_PATHS = frozenset(
    {
        "/auth/login",
        "/auth/signup",
        "/auth/oidc/exchange",
        "/auth/handoff/peek",
        "/auth/handoff/redeem",
    }
)
_DEFAULT_PORTS = {"http": 80, "https": 443}
_LOOPBACK_NAMES = frozenset({"localhost"})


def normalise_origin(value: str | None) -> str | None:
    """`scheme://host[:port]`, lower case, with the scheme's default port
    dropped and any path, query or trailing slash ignored. None for anything
    that isn't an http(s) URL with a host."""
    if not value:
        return None
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def is_loopback(host: str) -> bool:
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_extra_origin(entry: str) -> str:
    """One `gateway_extra_origins` entry: scheme, host and optional port only,
    and plain `http://` only for a loopback host. Returns
    the normalised origin; raises ValueError otherwise."""
    origin = normalise_origin(entry)
    parts = urlsplit(entry.strip())
    if origin is None or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError(
            "GATEWAY_EXTRA_ORIGINS entries must be scheme://host[:port], with no path"
        )
    if parts.scheme.lower() == "http" and not is_loopback(
        (parts.hostname or "").lower()
    ):
        raise ValueError(
            "GATEWAY_EXTRA_ORIGINS may use http:// only for localhost or a "
            "loopback address; use https:// for anything else"
        )
    return origin


def loopback_origins(port: int) -> tuple[str, ...]:
    """The server's own loopback addresses on `port`: where a person on the
    machine itself opens the dashboard switch-core serves."""
    return tuple(
        f"http://{host}:{port}" for host in ("localhost", "127.0.0.1", "[::1]")
    )


def allowed_origins(config: SwitchConfig) -> frozenset[str]:
    """The server's own origins that config names, and, when it serves the
    dashboard itself (`gateway_ui_dir`), its loopback addresses on its own
    port (`loopback_origins`). Never the request's `Host`: anyone can set it."""
    found: list[str | None] = [
        normalise_origin(config.gateway_public_url),
        normalise_origin(config.frontend_base_url),
    ]
    if config.gateway_sso_enabled:
        found.append(normalise_origin(config.gateway_oidc_redirect_url))
    found.extend(check_extra_origin(e) for e in config.gateway_extra_origins)
    if config.gateway_ui_dir is not None:
        found.extend(normalise_origin(o) for o in loopback_origins(config.server_port))
    return frozenset(o for o in found if o is not None)


def check_origin_setup(config: SwitchConfig, allowed: frozenset[str]) -> None:
    """Once at start: refuse to run with no server origins, and say how the
    check is running."""
    if not allowed:
        raise ValueError(
            "No server origins are configured, so the Origin check would refuse "
            "every browser request. Set GATEWAY_PUBLIC_URL (or FRONTEND_BASE_URL, "
            "or GATEWAY_EXTRA_ORIGINS for local development)."
        )
    if config.gateway_extra_origins:
        logger.warning(
            "GATEWAY_EXTRA_ORIGINS adds %d origin(s) to the Origin check; "
            "it's meant for local development only",
            len(config.gateway_extra_origins),
        )


def _headers(scope: Scope) -> dict[str, str]:
    """The request's headers by lower-case name; repeated `cookie` headers are
    joined with `; ` so every cookie header is checked, while other repeated
    headers keep their first value."""
    out: dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers") or []:
        name = raw_name.decode("latin-1").lower()
        value = raw_value.decode("latin-1")
        if name == "cookie" and name in out:
            out[name] = f"{out[name]}; {value}"
        else:
            out.setdefault(name, value)
    return out


def _has_cookie(cookie_header: str | None) -> bool:
    """Whether the request carries the sign-in cookie, read with the same
    parser sign-in uses (`request.cookies`, Starlette's `cookie_parser`), so
    the two always agree. If the name appears anywhere in the header, the
    request is checked too, so a malformed cookie can't hide it."""
    if not cookie_header:
        return False
    return COOKIE in cookie_parser(cookie_header) or COOKIE in cookie_header


def _is_sign_in(scope: Scope) -> bool:
    """Whether this is one of the sign-in routes, on the gateway app's own
    paths: a mount's prefix (`/gateway`) is taken off first."""
    path = scope.get("path") or ""
    root = scope.get("root_path") or ""
    if root and path.startswith(root):
        path = path[len(root) :]
    return path.rstrip("/") in SIGN_IN_PATHS


def refusal_rule(scope: Scope, allowed: frozenset[str]) -> str | None:
    """Which rule refuses this request, or None when it may pass."""
    if scope["type"] == "http":
        if scope["method"] not in CHECKED_METHODS:
            return None
    elif scope["type"] != "websocket":
        return None
    headers = _headers(scope)
    if not _has_cookie(headers.get("cookie")) and not (
        scope["type"] == "http" and _is_sign_in(scope)
    ):
        return None
    origin = headers.get("origin")
    if origin is not None:
        if origin.strip().lower() == "null":
            return "origin_null"
        return None if normalise_origin(origin) in allowed else "origin"
    referer = headers.get("referer")
    if referer is not None:
        return None if normalise_origin(referer) in allowed else "referer"
    # TODO: replace rule 3 below with this once the released Switch Console
    # sends X-Switch-Client (it doesn't as of v0.41.1). Until then a browser
    # without Fetch Metadata can be led into a forged cookie change.
    # if headers.get(CLIENT_HEADER):
    #     return None
    # if scope["type"] == "websocket":
    #     return "websocket_no_origin"
    # return "browser_no_origin"
    if "sec-fetch-site" in headers:
        # A browser: it sends Origin on every change and on every WebSocket
        # handshake, so one without is refused.
        if scope["type"] == "websocket":
            return "websocket_no_origin"
        return "browser_no_origin"
    # Rule 3, for a WebSocket too: Switch Console's main process opens the
    # change socket (`/changes/ws`) with Node's WebSocket, which sends the
    # cookie with no Origin, Referer or Sec-Fetch-Site.
    return None


class OriginCheckMiddleware:
    """The Origin check, on the gateway app, plus `X-Frame-Options: DENY` on
    every answer it sends. `allowed` are the origins config names;
    `installed` answers the origins of the apps installed in any workspace,
    asked only for a request whose origin `allowed` refuses."""

    def __init__(
        self,
        app: ASGIApp,
        allowed: Iterable[str],
        installed: Callable[[], Awaitable[frozenset[str]]],
    ) -> None:
        self.app = app
        self.allowed = frozenset(allowed)
        self.installed = installed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        rule = refusal_rule(scope, self.allowed)
        if rule in ("origin", "referer"):
            rule = refusal_rule(scope, self.allowed | await self.installed())
        if rule is not None:
            logger.warning(
                "Refused a cookie request that didn't come from Switch",
                extra={"method": scope.get("method", "WEBSOCKET"), "rule": rule},
            )
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4403})
                return
            await _send_refusal(send)
            return
        if scope["type"] == "websocket":
            await self.app(scope, receive, send)
            return

        async def send_with_frame_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(k.lower() == b"x-frame-options" for k, _ in headers):
                    headers.append((b"x-frame-options", b"DENY"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_frame_header)


async def _send_refusal(send: Send) -> None:
    body = json.dumps({"detail": REFUSAL}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"x-frame-options", b"DENY"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})

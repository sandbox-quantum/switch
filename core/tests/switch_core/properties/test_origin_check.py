"""Property tests for `api.csrf-enforced` (`switch_core.gateway.origin_check`).

Generates arbitrary combinations of HTTP methods, WebSocket handshakes,
repeated/smuggled `Cookie` headers, `Authorization` headers, `Origin` and
`Referer` spoofs, `Sec-Fetch-Site`, and sign-in paths against the real
`OriginCheckMiddleware` and `refusal_rule`.
"""

from __future__ import annotations

import asyncio
from collections.abc import MutableMapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from switch_core.gateway.origin_check import (
    CHECKED_METHODS,
    COOKIE,
    SIGN_IN_PATHS,
    OriginCheckMiddleware,
    allowed_origins,
    check_extra_origin,
    normalise_origin,
    refusal_rule,
)

ALLOWED = frozenset({"https://app.switch.example", "https://switch.example:8443"})

FOREIGN_ORIGINS = st.sampled_from(
    [
        "null",
        "NULL",
        "https://evil.example",
        "https://evil.switch.example",
        "https://app.switch.example.evil.com",
        "http://app.switch.example",
        "https://app.switch.example:8443",
        "https://switch.example",
        "https://switch.example:8444",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user@evil.example",
    ]
)

ALLOWED_ORIGIN_SPELLINGS = st.sampled_from(
    [
        "https://app.switch.example",
        "HTTPS://APP.SWITCH.EXAMPLE",
        "https://app.switch.example:443",
        "https://switch.example:8443",
        "https://SWITCH.EXAMPLE:8443/",
    ]
)

SAFE_METHODS = st.sampled_from(["GET", "HEAD", "OPTIONS"])
MUTATING_METHODS = st.sampled_from(sorted(CHECKED_METHODS))
SEC_FETCH_SITES = st.sampled_from(["same-origin", "same-site", "cross-site", "none"])


def _scope(
    *,
    scope_type: str = "http",
    method: str = "POST",
    path: str = "/gateway/rooms",
    root_path: str = "/gateway",
    headers: list[tuple[bytes, bytes]],
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "type": scope_type,
        "path": path,
        "root_path": root_path,
        "headers": headers,
    }
    if scope_type == "http":
        base["method"] = method
    return base


async def _run_middleware(
    scope: dict[str, Any],
    allowed: frozenset[str] = ALLOWED,
) -> tuple[bool, list[MutableMapping[str, Any]]]:
    called = False
    sent: list[MutableMapping[str, Any]] = []

    async def app(_scope: Any, _receive: Any, send: Any) -> None:
        nonlocal called
        called = True
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> MutableMapping[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    async def no_apps() -> frozenset[str]:
        return frozenset()

    middleware = OriginCheckMiddleware(app, allowed, no_apps)
    await middleware(scope, receive, send)
    return called, sent


@pytest.mark.property("api.csrf-enforced")
@given(
    scope_type=st.sampled_from(["http", "websocket"]),
    method=MUTATING_METHODS,
    foreign=FOREIGN_ORIGINS,
    use_referer=st.booleans(),
    prefix_cookies=st.lists(
        st.sampled_from(["other=1", "a=b; c=d", "session=xyz"]), max_size=3
    ),
    suffix_cookies=st.lists(st.sampled_from(["x=y", "theme=dark"]), max_size=2),
    with_bearer=st.booleans(),
    with_client_header=st.booleans(),
)
def test_foreign_origin_or_referer_with_cookie_is_always_refused(
    scope_type: str,
    method: str,
    foreign: str,
    use_referer: bool,
    prefix_cookies: list[str],
    suffix_cookies: list[str],
    with_bearer: bool,
    with_client_header: bool,
) -> None:
    """Any state-changing HTTP request or WebSocket carrying `switch_auth`
    (even smuggled in a later repeated `Cookie` header or alongside a Bearer
    token) with a foreign/null `Origin` or `Referer` is refused before the app."""
    headers: list[tuple[bytes, bytes]] = [
        (b"cookie", c.encode()) for c in prefix_cookies
    ]
    headers.append((b"cookie", f"{COOKIE}=tok".encode()))
    headers.extend((b"cookie", c.encode()) for c in suffix_cookies)
    if with_bearer:
        headers.append((b"authorization", b"Bearer fake-token"))
    if with_client_header:
        headers.append((b"x-switch-client", b"console"))
    if use_referer:
        headers.append((b"referer", f"{foreign}/some/page?q=1".encode()))
    else:
        headers.append((b"origin", foreign.encode()))

    scope = _scope(scope_type=scope_type, method=method, headers=headers)
    assert refusal_rule(scope, ALLOWED) is not None
    called, sent = asyncio.run(_run_middleware(scope))
    assert not called
    if scope_type == "http":
        assert sent[0]["status"] == 403
        resp_headers = {k.lower(): v for k, v in sent[0]["headers"]}
        assert resp_headers[b"x-frame-options"] == b"DENY"
    else:
        assert sent == [{"type": "websocket.close", "code": 4403}]


@pytest.mark.property("api.csrf-enforced")
@given(
    scope_type=st.sampled_from(["http", "websocket"]),
    method=MUTATING_METHODS,
    sec_fetch_site=SEC_FETCH_SITES,
    cookie_pos=st.integers(min_value=0, max_value=2),
)
def test_browser_without_origin_or_referer_is_refused(
    scope_type: str,
    method: str,
    sec_fetch_site: str,
    cookie_pos: int,
) -> None:
    """A browser (`Sec-Fetch-Site` present) sending `switch_auth` with neither
    `Origin` nor `Referer` is always refused."""
    cookies = [(b"cookie", b"a=1"), (b"cookie", b"b=2")]
    cookies.insert(cookie_pos, (b"cookie", f"{COOKIE}=secret".encode()))
    headers = [*cookies, (b"sec-fetch-site", sec_fetch_site.encode())]
    scope = _scope(scope_type=scope_type, method=method, headers=headers)
    rule = refusal_rule(scope, ALLOWED)
    assert rule == (
        "websocket_no_origin" if scope_type == "websocket" else "browser_no_origin"
    )


@pytest.mark.property("api.csrf-enforced")
@given(
    sign_in_path=st.sampled_from(sorted(SIGN_IN_PATHS)),
    trailing_slash=st.booleans(),
    mounted=st.booleans(),
    foreign=FOREIGN_ORIGINS,
    header_kind=st.sampled_from(["origin", "referer", "sec_fetch_site"]),
)
def test_sign_in_routes_are_checked_even_without_cookie(
    sign_in_path: str,
    trailing_slash: bool,
    mounted: bool,
    foreign: str,
    header_kind: str,
) -> None:
    """Sign-in routes refuse a foreign `Origin`, foreign `Referer`, or
    `Sec-Fetch-Site: cross-site` even when no cookie is present."""
    root = "/gateway" if mounted else ""
    path = f"{root}{sign_in_path}{'/' if trailing_slash else ''}"
    if header_kind == "origin":
        headers = [(b"origin", foreign.encode())]
    elif header_kind == "referer":
        headers = [(b"referer", f"{foreign}/page".encode())]
    else:
        headers = [(b"sec-fetch-site", b"cross-site")]
    scope = _scope(
        scope_type="http",
        method="POST",
        path=path,
        root_path=root,
        headers=headers,
    )
    assert refusal_rule(scope, ALLOWED) is not None
    called, sent = asyncio.run(_run_middleware(scope))
    assert not called
    assert sent[0]["status"] == 403


@pytest.mark.property("api.csrf-enforced")
@given(
    method=SAFE_METHODS,
    foreign=FOREIGN_ORIGINS,
    with_cookie=st.booleans(),
)
def test_safe_methods_always_pass_with_frame_header(
    method: str, foreign: str, with_cookie: bool
) -> None:
    """Safe HTTP methods (`GET`, `HEAD`, `OPTIONS`) are never refused by the
    Origin check, even with a cookie and foreign `Origin`."""
    headers: list[tuple[bytes, bytes]] = [(b"origin", foreign.encode())]
    if with_cookie:
        headers.append((b"cookie", f"{COOKIE}=ok".encode()))
    scope = _scope(scope_type="http", method=method, headers=headers)
    assert refusal_rule(scope, ALLOWED) is None
    called, sent = asyncio.run(_run_middleware(scope))
    assert called
    resp_headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert resp_headers[b"x-frame-options"] == b"DENY"


@pytest.mark.property("api.csrf-enforced")
@given(
    method=MUTATING_METHODS,
    foreign=FOREIGN_ORIGINS,
    with_bearer=st.booleans(),
)
def test_cookieless_non_sign_in_and_bearer_requests_pass(
    method: str, foreign: str, with_bearer: bool
) -> None:
    """Mutating requests without `switch_auth` to non-sign-in routes (including
    Bearer-authenticated controller calls) pass unchecked."""
    headers: list[tuple[bytes, bytes]] = [(b"origin", foreign.encode())]
    if with_bearer:
        headers.append((b"authorization", b"Bearer controller-token"))
    scope = _scope(scope_type="http", method=method, headers=headers)
    assert refusal_rule(scope, ALLOWED) is None
    called, _ = asyncio.run(_run_middleware(scope))
    assert called


@pytest.mark.property("api.csrf-enforced")
@given(
    sign_in_path=st.sampled_from(sorted(SIGN_IN_PATHS)),
    origin=ALLOWED_ORIGIN_SPELLINGS,
    mode=st.sampled_from(["origin", "referer", "console"]),
)
def test_sign_in_from_switch_or_console_passes(
    sign_in_path: str, origin: str, mode: str
) -> None:
    """Sign-in routes allow Switch's own `Origin`/`Referer` and Console's
    cookie-less requests (no `Origin`, `Referer`, or `Sec-Fetch-Site`)."""
    headers: list[tuple[bytes, bytes]] = []
    if mode == "origin":
        headers.append((b"origin", origin.encode()))
    elif mode == "referer":
        headers.append((b"referer", f"{origin.rstrip('/')}/login".encode()))
    scope = _scope(
        scope_type="http",
        method="POST",
        path=f"/gateway{sign_in_path}",
        root_path="/gateway",
        headers=headers,
    )
    assert refusal_rule(scope, ALLOWED) is None
    called, _ = asyncio.run(_run_middleware(scope))
    assert called


@pytest.mark.property("api.csrf-enforced")
@given(
    scope_type=st.sampled_from(["http", "websocket"]),
    method=MUTATING_METHODS,
    with_client_header=st.booleans(),
)
def test_console_request_without_browser_headers_passes(
    scope_type: str, method: str, with_client_header: bool
) -> None:
    """Console's main process sends `switch_auth` with no `Origin`, `Referer`,
    or `Sec-Fetch-Site` (rule 3) and passes on both HTTP and WebSocket."""
    headers: list[tuple[bytes, bytes]] = [
        (b"cookie", f"{COOKIE}=ok".encode()),
        (b"user-agent", b"node"),
    ]
    if with_client_header:
        headers.append((b"x-switch-client", b"console"))
    scope = _scope(scope_type=scope_type, method=method, headers=headers)
    assert refusal_rule(scope, ALLOWED) is None
    called, _ = asyncio.run(_run_middleware(scope))
    assert called


@pytest.mark.property("api.csrf-enforced")
@given(
    method=MUTATING_METHODS,
    origin=st.one_of(ALLOWED_ORIGIN_SPELLINGS, FOREIGN_ORIGINS),
    host=st.sampled_from(["attacker.example.com", "app.switch.example"]),
)
def test_empty_allowed_refuses_every_origin_and_forged_host(
    method: str, origin: str, host: str
) -> None:
    """With no origins configured, every browser `Origin` is refused even when
    the request's `Host` header matches (DNS rebinding)."""
    scope = _scope(
        scope_type="http",
        method=method,
        headers=[
            (b"cookie", f"{COOKIE}=ok".encode()),
            (b"host", host.encode()),
            (b"origin", origin.encode()),
        ],
    )
    assert refusal_rule(scope, frozenset()) is not None
    called, sent = asyncio.run(_run_middleware(scope, allowed=frozenset()))
    assert not called
    assert sent[0]["status"] == 403


@pytest.mark.property("api.csrf-enforced")
@given(
    method=MUTATING_METHODS,
    origin=ALLOWED_ORIGIN_SPELLINGS,
    use_referer=st.booleans(),
)
def test_allowed_origin_passes_and_sets_frame_header(
    method: str, origin: str, use_referer: bool
) -> None:
    """A request from a configured server origin passes and receives
    `X-Frame-Options: DENY`."""
    header = (
        (b"referer", f"{origin.rstrip('/')}/rooms".encode())
        if use_referer
        else (b"origin", origin.encode())
    )
    scope = _scope(
        scope_type="http",
        method=method,
        headers=[(b"cookie", f"{COOKIE}=ok".encode()), header],
    )
    assert normalise_origin(origin) in ALLOWED
    assert refusal_rule(scope, ALLOWED) is None
    called, sent = asyncio.run(_run_middleware(scope))
    assert called
    resp_headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert resp_headers[b"x-frame-options"] == b"DENY"


@pytest.mark.property("api.csrf-enforced")
@given(
    host=st.sampled_from(["example.com", "10.0.0.1", "192.168.1.10", "app.switch.dev"]),
    port=st.one_of(st.none(), st.integers(min_value=1, max_value=65535)),
)
def test_extra_origin_refuses_non_loopback_http(host: str, port: int | None) -> None:
    """`GATEWAY_EXTRA_ORIGINS` never accepts plain `http://` for a non-loopback host."""
    url = f"http://{host}" if port is None else f"http://{host}:{port}"
    with pytest.raises(ValueError, match="loopback"):
        check_extra_origin(url)


@pytest.mark.property("api.csrf-enforced")
@given(
    entry=st.sampled_from(
        [
            "https://dev.example.com/app",
            "https://dev.example.com/?x=1",
            "https://dev.example.com#frag",
            "ftp://dev.example.com",
            "dev.example.com",
            "",
        ]
    )
)
def test_extra_origin_refuses_malformed_values(entry: str) -> None:
    """`GATEWAY_EXTRA_ORIGINS` rejects paths, queries, fragments, non-HTTP
    schemes, bare hosts, and empty values."""
    with pytest.raises(ValueError, match="GATEWAY_EXTRA_ORIGINS"):
        check_extra_origin(entry)


def _serving_config(port: int, ui_dir: Path | None) -> SimpleNamespace:
    """Config with no origin named, as a server that serves the dashboard
    itself on `port` (`ui_dir` set) or serves none runs it."""
    return SimpleNamespace(
        gateway_public_url=None,
        frontend_base_url=None,
        gateway_sso_enabled=False,
        gateway_oidc_redirect_url=None,
        gateway_extra_origins=[],
        gateway_ui_dir=ui_dir,
        server_port=port,
    )


@pytest.mark.property("api.csrf-enforced")
@given(
    method=MUTATING_METHODS,
    port=st.integers(min_value=1, max_value=65535),
    other_port=st.integers(min_value=1, max_value=65535),
    loopback=st.sampled_from(["localhost", "127.0.0.1", "[::1]", "LocalHost"]),
    foreign_host=st.sampled_from(
        ["evil.example", "0.0.0.0", "10.0.0.1", "localhost.evil.example"]
    ),
    serves_dashboard=st.booleans(),
)
def test_the_dashboard_s_own_loopback_address_is_its_only_local_origin(
    method: str,
    port: int,
    other_port: int,
    loopback: str,
    foreign_host: str,
    serves_dashboard: bool,
) -> None:
    """A server serving the dashboard itself accepts its loopback addresses on
    its own port, over plain http, and nothing else it wasn't configured with:
    not another port, not https on that port, not another host, whatever the
    `Host` header claims. One serving no dashboard accepts none of them."""
    allowed = allowed_origins(
        _serving_config(port, Path("/srv/ui") if serves_dashboard else None)  # type: ignore[arg-type]
    )

    def rule(origin: str) -> str | None:
        return refusal_rule(
            _scope(
                method=method,
                headers=[
                    (b"cookie", f"{COOKIE}=ok".encode()),
                    (b"host", f"localhost:{port}".encode()),
                    (b"origin", origin.encode()),
                ],
            ),
            allowed,
        )

    own = rule(f"http://{loopback}:{port}")
    assert own is (None if serves_dashboard else "origin")
    if other_port != port:
        assert rule(f"http://{loopback}:{other_port}") == "origin"
    if port != 443:
        assert rule(f"https://{loopback}:{port}") == "origin"
    assert rule(f"http://{foreign_host}:{port}") == "origin"

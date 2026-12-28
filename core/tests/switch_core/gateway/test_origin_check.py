"""The shared Origin check for cookie-authenticated changes.
No database: a small app behind the
middleware stands in for the gateway."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switch_core.config import SwitchConfig
from switch_core.gateway.origin_check import (
    REFUSAL,
    OriginCheckMiddleware,
    allowed_origins,
    check_extra_origin,
    check_origin_setup,
    normalise_origin,
)

SERVER = "https://switch.example.com"
COOKIE = {"cookie": "switch_auth=session-token-zz7"}
MARKER = "zz-origin-marker-91c"


async def _no_apps() -> frozenset[str]:
    return frozenset()


def _app(allowed: frozenset[str]) -> tuple[FastAPI, list[str]]:
    calls: list[str] = []
    app = FastAPI()

    @app.post("/change")
    async def change() -> dict[str, bool]:
        calls.append("change")
        return {"ok": True}

    app.add_middleware(OriginCheckMiddleware, allowed=allowed, installed=_no_apps)
    return app, calls


def _client(allowed: frozenset[str] = frozenset({SERVER})) -> tuple[TestClient, list]:
    app, calls = _app(allowed)
    return TestClient(app, base_url="https://switch.example.com"), calls


def _refused(response) -> bool:
    return response.status_code == 403 and response.json() == {"detail": REFUSAL}


# ── The log ──────────────────────────────────────────────────────────────────


def test_the_warn_names_the_method_and_rule_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = _client()
    with caplog.at_level(logging.WARNING, logger="switch_core.gateway.origin_check"):
        client.post(
            "/change",
            headers={**COOKIE, "origin": f"https://{MARKER}.example.com"},
            content=MARKER.encode(),
        )
    records = [r for r in caplog.records if r.name.endswith("origin_check")]
    assert len(records) == 1
    record = records[0]
    assert (record.method, record.rule) == ("POST", "origin")  # type: ignore[attr-defined]
    text = record.getMessage() + repr(record.__dict__)
    assert MARKER not in text
    assert "session-token-zz7" not in text


# ── Building the allowed set ─────────────────────────────────────────────────


def _config(**overrides: object) -> SimpleNamespace:
    base = {
        "gateway_public_url": None,
        "frontend_base_url": None,
        "gateway_sso_enabled": False,
        "gateway_oidc_redirect_url": None,
        "gateway_extra_origins": [],
        "gateway_ui_dir": None,
        "server_port": 8000,
    }
    return SimpleNamespace(**{**base, **overrides})


def test_the_allowed_set_comes_from_config_only() -> None:
    config = _config(
        gateway_public_url="https://switch.example.com/",
        frontend_base_url="https://ui.example.com:443",
        gateway_sso_enabled=True,
        gateway_oidc_redirect_url="https://login.example.com/gateway/auth/oidc/callback",
        gateway_extra_origins=["http://localhost:5173"],
    )
    assert allowed_origins(config) == {  # type: ignore[arg-type]
        "https://switch.example.com",
        "https://ui.example.com",
        "https://login.example.com",
        "http://localhost:5173",
    }
    off = _config(gateway_oidc_redirect_url="https://login.example.com/cb")
    assert allowed_origins(off) == frozenset()  # type: ignore[arg-type]


def test_serving_the_dashboard_adds_its_own_loopback_addresses_on_its_port() -> None:
    serving = _config(gateway_ui_dir=Path("/srv/dashboard"), server_port=8000)
    assert allowed_origins(serving) == {  # type: ignore[arg-type]
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
    }
    # Enough to start with nothing else set.
    check_origin_setup(serving, allowed_origins(serving))  # type: ignore[arg-type]
    on_80 = _config(gateway_ui_dir=Path("/srv/dashboard"), server_port=80)
    assert "http://localhost" in allowed_origins(on_80)  # type: ignore[arg-type]
    # Without the dashboard, a loopback address is allowed only when named.
    assert allowed_origins(_config(server_port=8000)) == frozenset()  # type: ignore[arg-type]


def _local_dashboard() -> tuple[TestClient, list]:
    """The check as a server that serves the dashboard on :8000, with no
    origin configured, runs it."""
    app, calls = _app(allowed_origins(_config(gateway_ui_dir=Path("/srv/ui"))))  # type: ignore[arg-type]
    return TestClient(app, base_url="http://localhost:8000"), calls


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
        "http://LOCALHOST:8000/",
    ],
)
def test_the_local_dashboard_may_make_changes(origin: str) -> None:
    client, calls = _local_dashboard()
    response = client.post("/change", headers={**COOKIE, "origin": origin})
    assert response.status_code == 200
    assert calls == ["change"]


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:9999",
        "http://127.0.0.1:8001",
        "https://localhost:8000",
        "http://0.0.0.0:8000",
        "http://evil.example:8000",
    ],
)
def test_other_local_ports_and_hosts_stay_refused(origin: str) -> None:
    client, calls = _local_dashboard()
    # The Host header names the server's own address: it's never trusted.
    response = client.post(
        "/change", headers={**COOKIE, "host": "localhost:8000", "origin": origin}
    )
    assert _refused(response)
    assert calls == []


@pytest.mark.parametrize(
    "entry",
    [
        "http://localhost:5173",
        "http://127.0.0.1:8080",
        "http://[::1]:3000",
        "https://dev.example.com",
    ],
)
def test_an_extra_origin_is_scheme_host_and_port(entry: str) -> None:
    assert check_extra_origin(entry) == normalise_origin(entry)


def test_the_config_refuses_a_bad_extra_origin() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="loopback"):
        SwitchConfig.model_validate(
            {"gateway_extra_origins": ["http://dev.example.com"]}, strict=False
        )


def test_an_installed_apps_origin_is_asked_only_when_config_refuses_one() -> None:
    asked: list[str] = []

    async def installed() -> frozenset[str]:
        asked.append("asked")
        return frozenset({"https://apps.example.com"})

    app = FastAPI()

    @app.post("/change")
    async def change() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(
        OriginCheckMiddleware, allowed=frozenset({SERVER}), installed=installed
    )
    client = TestClient(app, base_url=SERVER)

    assert (
        client.post("/change", headers={**COOKIE, "origin": SERVER}).status_code == 200
    )
    assert asked == []
    from_app = {**COOKIE, "origin": "https://apps.example.com"}
    assert client.post("/change", headers=from_app).status_code == 200
    assert asked == ["asked"]
    elsewhere = {**COOKIE, "origin": "https://evil.example.com"}
    assert _refused(client.post("/change", headers=elsewhere))


def test_an_installed_plugins_screens_may_sign_in_and_make_changes() -> None:
    async def installed() -> frozenset[str]:
        return frozenset({"http://localhost:5174"})

    app = FastAPI()

    @app.post("/auth/login")
    async def login() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(
        OriginCheckMiddleware, allowed=frozenset({SERVER}), installed=installed
    )
    client = TestClient(app, base_url=SERVER)
    from_app = {"origin": "http://localhost:5174", "sec-fetch-site": "same-site"}
    assert client.post("/auth/login", headers=from_app).status_code == 200
    assert client.post("/auth/login", headers={**from_app, **COOKIE}).status_code == 200
    elsewhere = {"origin": "http://localhost:5175", "sec-fetch-site": "cross-site"}
    assert _refused(client.post("/auth/login", headers=elsewhere))


def test_start_up_fails_with_no_origins() -> None:
    with pytest.raises(ValueError, match="GATEWAY_PUBLIC_URL"):
        check_origin_setup(_config(), frozenset())  # type: ignore[arg-type]


def test_start_up_warns_about_extra_origins(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="switch_core.gateway.origin_check"):
        check_origin_setup(
            _config(gateway_extra_origins=["http://localhost:5173"]),  # type: ignore[arg-type]
            frozenset({"http://localhost:5173"}),
        )
    messages = [r.getMessage() for r in caplog.records]
    assert any("GATEWAY_EXTRA_ORIGINS" in m for m in messages)


@pytest.mark.parametrize(
    "cookie",
    [
        'bad="unterminated; switch_auth=session-token-zz7',
        "a=b; c; switch_auth=session-token-zz7",
        'x=\\"y; switch_auth=session-token-zz7',
        "switch_auth=session-token-zz7; =odd",
        "SWITCH_auth=no; switch_auth=session-token-zz7",
        "switch_auth=session-token-zz7",
        'x="planted; switch_auth=session-token-zz7',
        'x={"a":1}; switch_auth=session-token-zz7',
        "x=a b; switch_auth=session-token-zz7",
    ],
)
def test_a_malformed_cookie_beside_switch_auth_cant_hide_it(cookie: str) -> None:
    """Security: another cookie on the site, which a sibling
    subdomain can set, must never make the check miss `switch_auth` while
    sign-in still finds it."""
    from starlette.requests import cookie_parser

    assert "switch_auth" in cookie_parser(cookie)
    client, calls = _client()
    foreign = {"cookie": cookie, "origin": "https://evil.example.com"}
    assert _refused(client.post("/change", headers=foreign))
    assert calls == []


def test_people_s_routes_never_fall_back_from_a_bearer_to_the_cookie() -> None:
    """People's routes read only the `switch_auth` cookie.
    A bearer with no cookie is a 401, so there's no fallback either way."""
    from fastapi import HTTPException
    from starlette.requests import Request as StarletteRequest

    from switch_core.gateway.auth import _session_claims

    request = StarletteRequest(
        {
            "type": "http",
            "method": "GET",
            "path": "/me",
            "headers": [(b"authorization", b"Bearer eyJhbGciOiJIUzI1NiJ9.e30.c2ln")],
        }
    )
    with pytest.raises(HTTPException) as refused:
        _session_claims(request, SimpleNamespace())  # type: ignore[arg-type]
    assert refused.value.status_code == 401


# ── Switch web's hosted calls go through the check ─────────────


def _hosted_web_app(allowed: frozenset[str] = frozenset({SERVER})) -> TestClient:
    """The real routes Switch web's hosted pages change things with: agent
    management (create an agent, give or withdraw a login) and the person's
    cloud machine (ensure, lifecycle), mounted on a gateway app behind the middleware as
    Core mounts them (`mount_gateway_routes`, `create_gateway_app`). A refused
    request never reaches a route: no database is needed to show it."""
    from switch_core.gateway.agents import router as agents_router
    from switch_core.gateway.hosted_machines import router as hosted_machines_router
    from switch_core.management.wiring import mount_gateway_routes

    gateway = FastAPI()
    mount_gateway_routes(gateway)
    gateway.include_router(hosted_machines_router)
    gateway.include_router(agents_router, prefix="/agents")
    gateway.add_middleware(OriginCheckMiddleware, allowed=allowed, installed=_no_apps)
    outer = FastAPI()
    outer.mount("/gateway", gateway)
    return TestClient(outer, base_url=SERVER, raise_server_exceptions=False)


HOSTED_WEB_CHANGES = [
    ("POST", "/gateway/management/agents"),
    ("POST", "/gateway/hosted-machines/ensure"),
    ("POST", "/gateway/hosted-machines/m-1/lifecycle"),
    ("PUT", "/gateway/management/controllers/c-1/provider-logins/claude"),
    ("POST", "/gateway/management/controllers/c-1/provider-logins/codex/check"),
    ("DELETE", "/gateway/management/controllers/c-1/provider-logins/claude"),
    # Deleting a cloud agent from Switch web (slice 5): the same route as every agent.
    ("DELETE", "/gateway/agents/a-1"),
]


@pytest.mark.parametrize(("method", "path"), HOSTED_WEB_CHANGES)
@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://evil.example.com"},
        {"referer": "https://evil.example.com/page"},
        {"sec-fetch-site": "cross-site"},
    ],
)
def test_a_cross_origin_hosted_change_with_the_cookie_is_refused(
    method: str, path: str, headers: dict
) -> None:
    client = _hosted_web_app()
    response = client.request(method, path, headers={**COOKIE, **headers}, json={})
    assert _refused(response)


@pytest.mark.parametrize(("method", "path"), HOSTED_WEB_CHANGES)
def test_the_same_hosted_change_from_switch_web_passes_the_check(
    method: str, path: str
) -> None:
    """From Switch web's own page the check lets it through to the route, which
    then answers for itself (here without a database, never the check's 403)."""
    client = _hosted_web_app()
    response = client.request(
        method, path, headers={**COOKIE, "origin": SERVER}, json={}
    )
    assert not _refused(response)

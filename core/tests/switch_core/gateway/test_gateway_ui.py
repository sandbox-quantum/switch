"""switch-core serves the operator dashboard on the API's own origin.

What matters most is what it must not do: answer a request the API owns. The
dashboard runs ahead of the bearer middleware, so a page path that shadowed an
API route would serve HTML where an agent expects JSON, and would do it without
asking for credentials.
"""

import re
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send

from switch_core.bridges.agent.app import create_agent_bridge_app
from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
from switch_core.gateway.ui import (
    PAGE_PATHS,
    GatewayUi,
    GatewayUiMiddleware,
    GatewayUiNotBuiltError,
    dashboard_home,
    is_page,
)
from switch_core.keys import Keyring
from switch_core.observability.catalogue import HTTP_REQUESTS
from switch_core.observability.http import GATEWAY_UI_ROUTE, MetricsMiddleware
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS
from switch_core.skill_storage import SkillStorageSettings
from switch_core.trust.client import NullTrustClient
from tests.db_buffer import QuietRooms

_GATEWAY_SRC = Path(__file__).resolve().parents[4] / "gateway/src"
_APP_TSX = _GATEWAY_SRC / "App.tsx"
_ROUTE_TABLE = _GATEWAY_SRC / "routes/routeTable.tsx"
_REPO = Path(__file__).resolve().parents[4]
_NGINX_CONFIGS = (
    _REPO / "deploy/shared_resources/gateway-nginx.conf",
    _REPO / "deploy/remote/helm/switch/templates/gateway/configmap-nginx.yaml",
)

_INDEX = "<!doctype html><title>dashboard</title>"
_SCRIPT = "console.log('dashboard')"
_LOGO = "<svg/>"


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(_INDEX)
    (tmp_path / "assets/index-3f9a1c.js").write_text(_SCRIPT)
    (tmp_path / "switch_logo_dark.svg").write_text(_LOGO)
    return tmp_path


class _RejectEverything:
    """Stands in for the bearer middleware: nothing gets past without a key."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        await JSONResponse({"detail": "unauthorized"}, status_code=401)(
            scope, receive, send
        )


def _app(dist: Path, home: str | None = None) -> FastAPI:
    app = FastAPI()

    @app.post("/agents")
    async def register(request: Request) -> dict[str, str]:
        return {"registered": "yes"}

    @app.get("/rooms/special")
    async def special() -> dict[str, str]:
        return {"api": "yes"}

    app.add_middleware(_RejectEverything)
    app.add_middleware(
        GatewayUiMiddleware, ui=GatewayUi.load(dist), router=app.router, home=home
    )
    return app


def _client(dist: Path) -> TestClient:
    return TestClient(_app(dist))


# ── Which paths are pages ────────────────────────────────────────────────────


def _normalized(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _template(path: str) -> str:
    absolute = path if path.startswith("/") else f"/{path}"
    return re.sub(r":[A-Za-z_]+", "{}", absolute)


def _dashboard_routes() -> set[str]:
    """Every page route the dashboard declares, as an absolute template: the
    signed-out and onboarding screens in `App.tsx`, and every page, settings
    area and redirect of the signed-in dashboard in its route table, in both
    layouts. A redirect's old URL is served too, or a reload of it would 404
    instead of being sent on."""
    app = _APP_TSX.read_text()
    routes = {"/"} if re.search(r"<Route\s+index\b", app) else set()
    for path in re.findall(r'<Route\b[^>]*?\bpath="([^"]+)"', app, re.DOTALL):
        if path != "*":
            routes.add(_template(path))
    table = _ROUTE_TABLE.read_text()
    for path in re.findall(
        r'\b(?:page|settingsPage|personalSettingsPage|areaIndex|redirect)\(\s*"([^"]+)"',
        table,
    ):
        routes.add(_template(path))
    return routes


def test_the_page_list_is_exactly_the_dashboards_routes() -> None:
    declared = _dashboard_routes()
    listed = {_normalized(path) for path in PAGE_PATHS}
    assert declared, (
        "found no routes in gateway/src; have App.tsx or the route table moved?"
    )
    assert listed == declared, (
        "PAGE_PATHS in switch_core/gateway/ui.py must match the routes in "
        "gateway/src/App.tsx and gateway/src/routes/routeTable.tsx. "
        f"Missing: {sorted(declared - listed)}; "
        f"not in the dashboard: {sorted(listed - declared)}."
    )


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/login",
        "/rooms",
        "/rooms/",
        "/rooms/new",
        "/rooms/4b1d",
        "/rooms/4b1d/documents/77",
        "/resources/templates/9",
        "/agents",
        "/agents/4b1d",
        "/workspace",
        "/open/rooms",
        "/open/agent/a-1",
        "/open/messaging-apps/connect",
    ],
)
def test_a_dashboard_path_is_a_page(path: str) -> None:
    assert is_page(path)


@pytest.mark.parametrize(
    "path",
    [
        "/agents/4b1d/events",
        "/agents/4b1d/connection/ws",
        "/rooms/4b1d/members",
        "/health",
        "/mcp",
        "/gateway/rooms",
        "/v1/management/controllers",
        "/version",
        "",
        "/open",
        "/opened/rooms",
    ],
)
def test_any_other_path_is_not_a_page(path: str) -> None:
    assert not is_page(path)


def _agent_bridge_app(
    gateway_ui: GatewayUi | None,
    public_url: str | None = None,
    sign_in_callback: str | None = None,
) -> FastAPI:
    class _Config:
        gateway_public_url = public_url
        gateway_sso_enabled = sign_in_callback is not None
        gateway_oidc_redirect_url = sign_in_callback
        agent_auth_cache_ttl_seconds = 1
        agent_auth_cache_max_entries = 16
        agent_open_limit = 8
        request_max_bytes = 4 * 1024 * 1024
        upload_max_bytes = 64 * 1024 * 1024
        plugin_relay_max_bytes = 50 * 1024 * 1024
        skill_limits = DEFAULT_SKILL_LIMITS
        skill_storage_settings = SkillStorageSettings()
        feature_flags: dict[str, bool] = {}
        keyring = Keyring.parse("test:" + "x" * 40, legacy_secret=None)
        oauth_issuer_url = None
        oauth_audience = None
        quota_agents_per_user = 100
        quota_agents_per_workspace = 500
        quota_subagents_per_agent = 100
        quota_rooms_per_workspace = 5000
        quota_rooms_per_user_per_hour = 100
        quota_api_keys_per_user = 50
        quota_controllers_per_user = 20
        quota_enrollment_codes_per_user = 10
        oauth_verify_issuer = True
        id_server_name = "test"
        service_connections_enabled = True
        db_pool_size = 30
        db_max_overflow = 10
        agent_pool_share = 0.5
        agent_requests_per_caller = 4
        agent_unknown_token_lookups = 4
        agent_open_caller_share = 0.5

    app, _ = create_agent_bridge_app(
        agent_store=object(),  # type: ignore[arg-type]
        agent_session_store=object(),  # type: ignore[arg-type]
        room_store=object(),  # type: ignore[arg-type]
        room_service=object(),  # type: ignore[arg-type]
        client_lifecycle=object(),  # type: ignore[arg-type]
        collab_lifecycle=object(),  # type: ignore[arg-type]
        event_buffer=EventBuffer(
            object(), sequence_base=0, rooms=QuietRooms(), session_slots=None
        ),  # type: ignore[arg-type]
        resource_service=object(),  # type: ignore[arg-type]
        api_key_store=object(),  # type: ignore[arg-type]
        external_user_store=object(),  # type: ignore[arg-type]
        bridge_store=object(),  # type: ignore[arg-type]
        session_factory=object(),
        config=_Config(),  # type: ignore[arg-type]
        approval_outcomes=object(),  # type: ignore[arg-type]
        controller_auth=None,
        trust_client=NullTrustClient(),
        gateway_ui=gateway_ui,
    )
    return app


def test_the_api_wins_a_path_both_could_answer(dist: Path) -> None:
    # `/rooms/special` fits the dashboard's `/rooms/{room_id}`, but the app has
    # a GET route there, so it reaches the app (here, a rejection) and is never
    # served the page.
    assert _client(dist).get("/rooms/special").status_code == 401
    assert _client(dist).head("/rooms/special").status_code == 401


def test_a_route_added_after_the_middleware_still_wins(dist: Path) -> None:
    app = _app(dist)
    client = TestClient(app)
    assert client.get("/rooms/later").text == _INDEX

    @app.get("/rooms/later")
    async def later() -> dict[str, str]:
        return {"api": "yes"}

    assert client.get("/rooms/later").status_code == 401


def test_a_route_declared_for_head_alone_still_wins(dist: Path) -> None:
    app = _app(dist)

    @app.api_route("/rooms/probe", methods=["HEAD"])
    async def probe() -> None:
        return None

    client = TestClient(app)
    assert client.head("/rooms/probe").status_code == 401
    assert client.get("/rooms/probe").status_code == 401


def test_the_agent_apis_own_get_under_agents_is_not_a_page(dist: Path) -> None:
    # The one place the API and the dashboard meet today: `/agents/{agent_id}`
    # is a page, and the API answers GET `/agents/feature-flags`.
    client = TestClient(_agent_bridge_app(gateway_ui=GatewayUi.load(dist)))
    response = client.get("/agents/feature-flags")
    assert response.status_code == 401
    assert response.text != _INDEX


# ── Loading a build ──────────────────────────────────────────────────────────


def test_a_directory_with_no_build_is_refused(tmp_path: Path) -> None:
    with pytest.raises(GatewayUiNotBuiltError, match="GATEWAY_UI_DIR"):
        GatewayUi.load(tmp_path)


def test_a_missing_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(GatewayUiNotBuiltError, match="no index.html"):
        GatewayUi.load(tmp_path / "absent")


def test_a_path_that_climbs_out_of_the_build_resolves_to_nothing(dist: Path) -> None:
    # Only exact names are served, so there is nothing to climb with; the HTTP
    # client would normalise the dots away before sending, so this asks directly.
    ui = GatewayUi.load(dist)
    assert ui.resolve("/assets/../index.html") is None
    assert ui.resolve("/../index.html") is None


def test_every_built_file_is_indexed_by_its_url_path(dist: Path) -> None:
    ui = GatewayUi.load(dist)
    assert set(ui.files) == {
        "/index.html",
        "/assets/index-3f9a1c.js",
        "/switch_logo_dark.svg",
    }
    assert ui.index == dist / "index.html"


# ── Serving ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path", ["/", "/rooms", "/rooms/4b1d", "/agents", "/agents/4b1d", "/login"]
)
def test_a_page_is_the_index_and_is_always_revalidated(dist: Path, path: str) -> None:
    response = _client(dist).get(path)
    assert response.status_code == 200
    assert response.text == _INDEX
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"


def test_a_hashed_asset_is_cached_for_good(dist: Path) -> None:
    response = _client(dist).get("/assets/index-3f9a1c.js")
    assert response.status_code == 200
    assert response.text == _SCRIPT
    assert "javascript" in response.headers["content-type"]
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_an_unhashed_file_is_revalidated(dist: Path) -> None:
    response = _client(dist).get("/switch_logo_dark.svg")
    assert response.status_code == 200
    assert response.text == _LOGO
    assert response.headers["cache-control"] == "no-cache"


def test_a_head_request_gets_headers_and_no_body(dist: Path) -> None:
    response = _client(dist).head("/rooms")
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == str(len(_INDEX))


@pytest.mark.parametrize(
    "path",
    [
        "/agents/4b1d/events",
        "/health",
        "/mcp",
        "/assets/missing.js",
        "/rooms/4b1d/members",
    ],
)
def test_a_get_the_dashboard_does_not_own_reaches_the_api(
    dist: Path, path: str
) -> None:
    response = _client(dist).get(path)
    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


@pytest.mark.parametrize(
    "headers",
    [
        {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        {"sec-fetch-mode": "navigate"},
    ],
)
def test_a_browser_at_a_path_nothing_answers_gets_the_dashboard_with_a_404(
    dist: Path, headers: dict[str, str]
) -> None:
    response = _client(dist).get("/settings/no-such-page", headers=headers)
    assert response.status_code == 404
    assert response.text == _INDEX
    assert response.headers["cache-control"] == "no-cache"


def test_a_browser_at_an_api_path_still_reaches_the_api(dist: Path) -> None:
    response = _client(dist).get("/rooms/special", headers={"accept": "text/html"})
    assert response.status_code == 401


def test_an_api_call_to_a_path_nothing_answers_is_not_given_a_page(dist: Path) -> None:
    response = _client(dist).get(
        "/settings/no-such-page", headers={"accept": "application/json"}
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


@pytest.mark.parametrize("path", ["/", "/rooms", "/assets/index-3f9a1c.js"])
def test_every_dashboard_answer_refuses_framing_and_foreign_script(
    dist: Path, path: str
) -> None:
    headers = _client(dist).get(path).headers
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    policy = headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy
    assert "script-src 'self'" in policy
    assert "unsafe-eval" not in policy


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_only_a_read_is_answered_at_a_page_path(dist: Path, method: str) -> None:
    # `/agents` is where an agent registers, with a POST.
    response = _client(dist).request(method, "/agents")
    assert response.status_code == 401


# ── On the real agent bridge app ─────────────────────────────────────────────


def test_the_agent_bridge_serves_pages_without_a_key(dist: Path) -> None:
    client = TestClient(_agent_bridge_app(gateway_ui=GatewayUi.load(dist)))
    for path in ("/", "/agents", "/agents/4b1d", "/rooms/4b1d"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.text == _INDEX


def test_the_agent_bridge_still_demands_a_key_for_the_api(dist: Path) -> None:
    client = TestClient(_agent_bridge_app(gateway_ui=GatewayUi.load(dist)))
    assert client.post("/agents", json={}).status_code == 401
    assert client.get("/agents/4b1d/events").status_code == 401
    assert client.get("/version").status_code == 401


def test_without_a_build_the_agent_bridge_serves_no_pages() -> None:
    client = TestClient(_agent_bridge_app(gateway_ui=None))
    assert client.get("/").status_code == 401
    assert client.get("/rooms").status_code == 401


# ── One host for the dashboard ───────────────────────────────────────────────
#
# A session cookie is its host's, so a page open at another address than the
# one vendors return connector sign-ins to has no session when the browser
# comes back. switch-core answers on every address that reaches it, the API's
# own included, so its pages send the browser to the home address.

_HOME = "https://switch.example.com"


def _away(dist: Path, home: str | None = _HOME) -> TestClient:
    """A browser on another address than the dashboard's home."""
    return TestClient(
        _app(dist, home=home),
        base_url="https://switch-api.example.com",
        follow_redirects=False,
    )


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/", f"{_HOME}/"),
        ("/rooms/4b1d", f"{_HOME}/rooms/4b1d"),
        (
            "/connectors/github?sign_in=abc&tab=1",
            f"{_HOME}/connectors/github?sign_in=abc&tab=1",
        ),
        ("/open/rooms/a%20b%2Fc", f"{_HOME}/open/rooms/a%20b%2Fc"),
    ],
)
def test_a_page_at_another_host_is_sent_home_with_its_path_and_query(
    dist: Path, path: str, location: str
) -> None:
    response = _away(dist).get(path)
    assert response.status_code == 302
    assert response.headers["location"] == location


def test_a_head_for_a_page_at_another_host_is_sent_home_too(dist: Path) -> None:
    response = _away(dist).head("/rooms")
    assert response.status_code == 302
    assert response.headers["location"] == f"{_HOME}/rooms"


def test_a_browser_at_no_page_on_another_host_is_sent_home(dist: Path) -> None:
    response = _away(dist).get("/settings/gone", headers={"accept": "text/html"})
    assert response.status_code == 302
    assert response.headers["location"] == f"{_HOME}/settings/gone"


@pytest.mark.parametrize(
    "base_url", [_HOME, "https://switch.example.com:8443", "http://switch.example.com"]
)
def test_a_page_at_the_home_host_is_served_whatever_the_port_or_scheme(
    dist: Path, base_url: str
) -> None:
    # A cookie is the host's, whatever the port; a proxy may also drop the
    # port, or reach switch-core over plain http, so only the host counts.
    client = TestClient(_app(dist, home=_HOME), base_url=base_url)
    response = client.get("/rooms", follow_redirects=False)
    assert response.status_code == 200
    assert response.text == _INDEX


def test_without_a_home_a_page_is_served_at_any_host(dist: Path) -> None:
    response = _away(dist, home=None).get("/rooms")
    assert response.status_code == 200
    assert response.text == _INDEX


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        # An API route both could answer, asked for by a browser.
        ("GET", "/rooms/special", {"accept": "text/html"}),
        # An agent registering, at a page's path.
        ("POST", "/agents", {}),
        # An API call nothing answers.
        ("GET", "/settings/gone", {"accept": "application/json"}),
        ("GET", "/agents/4b1d/events", {}),
        ("GET", "/health", {}),
    ],
)
def test_api_traffic_at_another_host_is_never_redirected(
    dist: Path, method: str, path: str, headers: dict[str, str]
) -> None:
    response = _away(dist).request(method, path, headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}


def test_the_dashboards_files_at_another_host_are_served_where_asked(
    dist: Path,
) -> None:
    # Only a page moves the browser; the files a page loads come from wherever
    # it is, so nothing it already has open breaks.
    response = _away(dist).get("/assets/index-3f9a1c.js")
    assert response.status_code == 200
    assert response.text == _SCRIPT


def test_on_the_agent_bridge_pages_go_home_and_agents_stay(dist: Path) -> None:
    client = TestClient(
        _agent_bridge_app(GatewayUi.load(dist), public_url=_HOME),
        base_url="https://switch-api.example.com",
        follow_redirects=False,
    )
    # The API first: the page's redirect leaves the bounce mark on the client.
    feature_flags = client.get("/agents/feature-flags", headers={"accept": "text/html"})
    assert feature_flags.status_code == 401
    assert client.post("/agents", json={}).status_code == 401
    assert client.get("/agents/4b1d/events").status_code == 401
    assert client.get("/version").status_code == 401
    page = client.get("/agents/4b1d")
    assert page.status_code == 302
    assert page.headers["location"] == f"{_HOME}/agents/4b1d"


def test_a_browser_sent_back_from_home_is_served_rather_than_bounced(
    dist: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A proxy that rewrites the Host header, or one that redirects the home
    address back here, would otherwise bounce the browser between the two for
    good. The redirect leaves a short-lived mark on the host it leaves; coming
    back with it, the page is served here and the loop is logged."""
    client = _away(dist)
    sent = client.get("/rooms")
    assert sent.status_code == 302
    with caplog.at_level("WARNING", logger="switch_core.gateway.ui"):
        back = client.get("/rooms")
    assert back.status_code == 200
    assert back.text == _INDEX
    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "switch-api.example.com" in warning.getMessage()
    assert _HOME in warning.getMessage()


def test_the_bounce_mark_is_brief_and_only_a_mark(dist: Path) -> None:
    cookie = _away(dist).get("/rooms").headers["set-cookie"].lower()
    assert "max-age=30" in cookie
    assert "httponly" in cookie
    assert "path=/" in cookie
    assert "samesite=lax" in cookie
    assert "secure" in cookie


@pytest.mark.parametrize(
    ("public_url", "sign_in_callback", "home"),
    [
        (None, None, None),
        (None, f"{_HOME}/gateway/auth/oidc/callback", None),
        (_HOME, None, _HOME),
        ("https://switch.example.com/", None, _HOME),
        ("http://localhost:8000", None, "http://localhost:8000"),
        (_HOME, f"{_HOME}/gateway/auth/oidc/callback", _HOME),
        # Another port on the same host shares the sign-in's cookie.
        (_HOME, "https://switch.example.com:8443/cb", _HOME),
    ],
)
def test_home_is_where_vendors_return_sign_ins(
    public_url: str | None, sign_in_callback: str | None, home: str | None
) -> None:
    assert dashboard_home(public_url, sign_in_callback) == home


def test_no_home_when_single_sign_on_returns_to_another_host(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Single sign-on leaves its session on the host it returns to. Sending
    that host's pages to another could send the person to sign in again, and
    back, round and round, so pages stay where they are, and the log says why
    for whoever runs the server."""
    with caplog.at_level("INFO", logger="switch_core.gateway.ui"):
        home = dashboard_home(
            "https://switch-api.example.com",
            "https://switch-gateway.example.com/gateway/auth/oidc/callback",
        )
    assert home is None
    [record] = caplog.records
    assert "https://switch-api.example.com" in record.getMessage()
    assert "https://switch-gateway.example.com" in record.getMessage()


def test_the_agent_bridge_keeps_pages_put_when_sign_in_returns_elsewhere(
    dist: Path,
) -> None:
    client = TestClient(
        _agent_bridge_app(
            GatewayUi.load(dist),
            public_url=_HOME,
            sign_in_callback="https://switch-api.example.com/gateway/auth/oidc/callback",
        ),
        base_url="https://switch-api.example.com",
        follow_redirects=False,
    )
    assert client.get("/rooms").status_code == 200


# ── Metrics ──────────────────────────────────────────────────────────────────


@pytest.fixture
def registry():
    registry = MetricsRegistry()
    install(registry)
    yield registry
    uninstall()


def test_every_page_load_is_counted_under_one_label(
    dist: Path, registry: MetricsRegistry
) -> None:
    app = FastAPI()
    app.add_middleware(_RejectEverything)
    app.add_middleware(
        GatewayUiMiddleware, ui=GatewayUi.load(dist), router=app.router, home=None
    )
    app.add_middleware(MetricsMiddleware)
    client = TestClient(app)
    for path in ("/rooms/a", "/rooms/b", "/assets/index-3f9a1c.js", "/agents/c"):
        client.get(path)

    payload = next(p for p in registry.collect() if p.name == HTTP_REQUESTS.name)
    counts = {
        point.attributes["route"]: point.value
        for point in payload.numbers
        if point.attributes["status_class"] == "2xx"
    }
    # A label per page would be a series per room id.
    assert counts == {GATEWAY_UI_ROUTE: 4.0}


@pytest.mark.parametrize("config", _NGINX_CONFIGS, ids=lambda p: p.name)
def test_the_gateway_containers_nginx_caches_like_switch_core(config: Path) -> None:
    """A deploy that serves the dashboard from the gateway container's nginx
    must revalidate index.html too, or a browser holding the last build's
    index.html asks for chunks the deploy removed."""
    text = config.read_text()
    assert re.search(
        r"map \$uri \$gateway_cache_control \{\s*"
        r'~\^/assets/ "public, max-age=31536000, immutable";\s*'
        r'default "no-cache";\s*\}',
        text,
    )
    assert "add_header Cache-Control $gateway_cache_control always;" in text

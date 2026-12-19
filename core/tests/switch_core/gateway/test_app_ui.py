from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from switch_core.gateway.app_ui import AppUi, AppUiMiddleware, AppUiNotBuiltError


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>app</html>")
    (tmp_path / "assets" / "app.js").write_text("go()")
    (tmp_path / "config.json").write_text('{"built": true}')
    ui = AppUi.load(
        directory=tmp_path,
        prefix="/playground/",
        frame_src=("https://store.example.com",),
        config={"designerAgent": "designer"},
    )
    api = Starlette(routes=[Route("/other", lambda request: PlainTextResponse("api"))])
    return TestClient(AppUiMiddleware(api, ui), follow_redirects=False)


def test_serves_the_app_and_its_pages_under_its_path(client: TestClient) -> None:
    assert client.get("/playground").headers["location"] == "/playground/"
    page = client.get("/playground/")
    assert page.text == "<html>app</html>"
    policy = page.headers["content-security-policy"]
    assert "frame-src https://store.example.com" in policy
    assert "frame-ancestors 'none'" in policy
    assert page.headers["x-frame-options"] == "DENY"
    assert client.get("/playground/d/room-1").text == "<html>app</html>"
    assert (
        client.get("/playground/assets/app.js")
        .headers["cache-control"]
        .startswith("public")
    )
    assert client.get("/playground/missing.js").status_code == 404


def test_answers_config_from_the_setting_not_the_build(client: TestClient) -> None:
    assert client.get("/playground/config.json").json() == {"designerAgent": "designer"}


def test_leaves_everything_else_alone(client: TestClient) -> None:
    assert client.get("/other").text == "api"


def test_refuses_a_directory_with_no_build(tmp_path: Path) -> None:
    with pytest.raises(AppUiNotBuiltError):
        AppUi.load(directory=tmp_path, prefix="/playground/", frame_src=(), config=None)


def test_no_config_is_a_404(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("x")
    ui = AppUi.load(
        directory=tmp_path, prefix="/playground/", frame_src=(), config=None
    )
    client = TestClient(AppUiMiddleware(Starlette(), ui))
    assert client.get("/playground/config.json").status_code == 404
    assert (
        "frame-src 'none'"
        in client.get("/playground/").headers["content-security-policy"]
    )

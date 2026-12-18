"""Tests for `SLACK_API_BASE_URL` validation, caching, warning disclosure,
`AsyncWebClient` + `own_app_setup` wiring, and loopback `MESSAGING_PUBLIC_URL`."""

from __future__ import annotations

import logging

import httpx
import pytest
from slack_sdk.web.async_client import AsyncWebClient

from switch_core.bridges.collaboration.own_app_setup import _slack_call_with_scopes
from switch_core.bridges.collaboration.slack.api_base import (
    slack_api_base_url,
    slack_web_client,
)
from tests.switch_core.test_config_slack_app import _config


@pytest.fixture(autouse=True)
def _clear_base_url_cache():
    slack_api_base_url.cache_clear()
    yield
    slack_api_base_url.cache_clear()


def test_slack_api_base_url_defaults_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_API_BASE_URL", raising=False)
    assert slack_api_base_url() is None
    assert slack_web_client("xoxb-test").base_url == AsyncWebClient.BASE_URL
    assert slack_web_client().base_url == AsyncWebClient.BASE_URL


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("http://127.0.0.1:9999/slack/api", "http://127.0.0.1:9999/slack/api/"),
        ("http://localhost:9999/api/", "http://localhost:9999/api/"),
        ("http://[::1]:9999/api", "http://[::1]:9999/api/"),
        ("https://slack-sim.internal/api", "https://slack-sim.internal/api/"),
    ],
)
def test_slack_api_base_url_allows_loopback_http_and_https_with_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    raw: str,
    expected: str,
) -> None:
    monkeypatch.setenv("SLACK_API_BASE_URL", raw)
    with caplog.at_level(logging.WARNING):
        assert slack_api_base_url() == expected
        # Cached: second call does not re-log or re-read env.
        monkeypatch.delenv("SLACK_API_BASE_URL", raising=False)
        assert slack_api_base_url() == expected
        assert slack_web_client("xoxb-test").base_url == expected
        assert slack_web_client().base_url == expected
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert expected in warnings[0].getMessage()


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://fake-slack:9999/api",
        "http://example.com/api",
        "ftp://127.0.0.1:9999/api",
        "not-a-url",
    ],
)
def test_slack_api_base_url_refuses_non_loopback_http_and_malformed_urls(
    monkeypatch: pytest.MonkeyPatch, bad_url: str
) -> None:
    monkeypatch.setenv("SLACK_API_BASE_URL", bad_url)
    with pytest.raises(ValueError):
        slack_api_base_url()


async def test_own_app_setup_honors_slack_api_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SLACK_API_BASE_URL", "http://127.0.0.1:9999/api")
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"ok": True},
            headers={"x-oauth-scopes": "chat:write,channels:read"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        body, scopes = await _slack_call_with_scopes(http, "auth.test", "xoxb-test")
    assert body == {"ok": True}
    assert scopes == {"chat:write", "channels:read"}
    assert seen_urls == ["http://127.0.0.1:9999/api/auth.test"]


def test_messaging_public_url_allows_loopback_http_with_warning_and_refuses_remote_http(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = _config(messaging_public_url="http://127.0.0.1:8000")
    assert cfg.messaging_public_url == "http://127.0.0.1:8000"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("http://127.0.0.1:8000" in w.getMessage() for w in warnings)

    with pytest.raises(ValueError, match="MESSAGING_PUBLIC_URL must be https"):
        _config(messaging_public_url="http://switch.example")

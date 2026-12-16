"""Tests for `SLACK_API_BASE_URL` override on `SlackAdapter`'s `AsyncWebClient`."""

from __future__ import annotations

import pytest
from slack_sdk.web.async_client import AsyncWebClient

from switch_core.bridges.collaboration.slack.adapter import (
    _slack_api_base_url,
    _slack_web_client,
)


def test_slack_api_base_url_defaults_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_API_BASE_URL", raising=False)
    assert _slack_api_base_url() is None
    client = _slack_web_client("xoxb-test")
    assert client.base_url == AsyncWebClient.BASE_URL


def test_slack_api_base_url_normalizes_trailing_slash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SLACK_API_BASE_URL", "http://127.0.0.1:9999/slack/api")
    assert _slack_api_base_url() == "http://127.0.0.1:9999/slack/api/"
    client = _slack_web_client("xoxb-test")
    assert client.base_url == "http://127.0.0.1:9999/slack/api/"

    monkeypatch.setenv("SLACK_API_BASE_URL", "http://127.0.0.1:9999/slack/api/")
    assert _slack_api_base_url() == "http://127.0.0.1:9999/slack/api/"

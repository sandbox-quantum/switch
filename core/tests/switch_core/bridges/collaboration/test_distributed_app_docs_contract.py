"""Shared distributed-app doc contract across Discord, Slack, and Telegram.

Each `docs/old/bridges/<PLATFORM>_DISTRIBUTED_APP.md` carries a pinned JSON
contract block (scopes, URLs, webhook updates, and manifest settings) that
operators paste into the platform. Nothing checks it at runtime, so these tests
parse each block directly from the markdown and verify it matches the code.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from switch_core.bridges.collaboration.discord.install import (
    PERMISSIONS as DISCORD_PERMISSIONS,
)
from switch_core.bridges.collaboration.discord.install import (
    SCOPES as DISCORD_SCOPES,
)
from switch_core.bridges.collaboration.install import (
    commands_path,
    events_path,
    interactive_path,
    oauth_callback_path,
    public_url,
)
from switch_core.bridges.collaboration.own_app_setup import slack_manifest
from switch_core.bridges.collaboration.slack.adapter import OFFICIAL_COMMAND_PREFIX
from switch_core.bridges.collaboration.slack.install import BOT_SCOPES as SLACK_SCOPES
from switch_core.bridges.collaboration.telegram.app_client import ALLOWED_UPDATES
from switch_core.feature_flags import KNOWN_FEATURE_FLAGS

_DOCS_DIR = Path(__file__).resolve().parents[5] / "docs" / "old" / "bridges"
_HOST = "https://HOST"


def _doc_json(platform: str) -> dict[str, Any]:
    doc = _DOCS_DIR / f"{platform.upper()}_DISTRIBUTED_APP.md"
    blocks = re.findall(r"```json\n(.*?)\n```", doc.read_text(), re.DOTALL)
    assert len(blocks) == 1, (
        f"expected exactly one json block in {doc.name}, found {len(blocks)}"
    )
    return dict(json.loads(blocks[0]))


# ── Shared contracts across platforms ────────────────────────────────────────


@pytest.mark.parametrize(
    ("platform", "extract", "expected"),
    [
        ("discord", lambda d: tuple(d["scopes"]), DISCORD_SCOPES),
        (
            "slack",
            lambda d: tuple(d["oauth_config"]["scopes"]["bot"]),
            SLACK_SCOPES,
        ),
    ],
)
def test_doc_requests_exact_scopes_in_order(
    platform: str, extract: Any, expected: tuple[str, ...]
) -> None:
    assert extract(_doc_json(platform)) == expected


@pytest.mark.parametrize(
    ("platform", "extract"),
    [
        ("discord", lambda d: d["redirect_uri"]),
        ("slack", lambda d: d["oauth_config"]["redirect_urls"][0]),
    ],
)
def test_doc_registers_served_oauth_redirect_uri(platform: str, extract: Any) -> None:
    expected = public_url(_HOST, oauth_callback_path(platform))
    doc = _doc_json(platform)
    assert extract(doc) == expected
    if platform == "slack":
        assert doc["oauth_config"]["redirect_urls"] == [expected]


@pytest.mark.parametrize(
    ("platform", "extract"),
    [
        ("slack", lambda d: d["settings"]["event_subscriptions"]["request_url"]),
        ("telegram", lambda d: d["url"]),
    ],
)
def test_doc_registers_served_events_url(platform: str, extract: Any) -> None:
    assert extract(_doc_json(platform)) == public_url(_HOST, events_path(platform))


# ── Platform-specific pinned settings ────────────────────────────────────────


def test_discord_doc_pins_permission_integer() -> None:
    assert int(_doc_json("discord")["permissions"]) == DISCORD_PERMISSIONS


def test_telegram_doc_pins_allowed_updates() -> None:
    assert _doc_json("telegram")["allowed_updates"] == list(ALLOWED_UPDATES)


def test_slack_manifest_served_interactivity_and_commands_paths() -> None:
    manifest = _doc_json("slack")
    assert manifest["settings"]["interactivity"]["request_url"] == public_url(
        _HOST, interactive_path("slack")
    )
    expected_cmd = public_url(_HOST, commands_path("slack"))
    assert {c["url"] for c in manifest["features"]["slash_commands"]} == {expected_cmd}


def test_slack_manifest_distribution_flags_and_command_prefix() -> None:
    manifest = _doc_json("slack")
    assert manifest["settings"]["socket_mode_enabled"] is False
    assert "agent_view" not in manifest["features"]
    assert manifest["settings"]["org_deploy_enabled"] is False

    flags = dict.fromkeys(KNOWN_FEATURE_FLAGS, True)
    expected_commands = [
        f"/{OFFICIAL_COMMAND_PREFIX}{entry['command'].removeprefix('/')}"
        for entry in slack_manifest(flags)["features"]["slash_commands"]
    ]
    registered = [entry["command"] for entry in manifest["features"]["slash_commands"]]
    assert registered == expected_commands

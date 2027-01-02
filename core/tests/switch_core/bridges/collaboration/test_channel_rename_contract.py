"""Shared channel-rename contract across Mattermost, Slack, and Teams.

Each adapter hands a channel rename to the registered rename handler once,
never relays the system event as chat, keeps its own cached channel name
current where it maintains one, skips malformed renames loudly, and ignores
unrelated system/conversation-update events.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.models import InboundMessage
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)

TEAMS_TEAM = "19:team-general@thread.tacv2"
TEAMS_CHANNEL = "19:payments@thread.tacv2"
TEAMS_GROUP_CHAT = "19:groupchat@thread.v2"


@dataclass
class RenameHarness:
    platform: str
    dispatch_rename: Callable[[], Awaitable[None]]
    expected_rename: tuple[str, str, str]
    renamed: list[tuple[str, str, str]]
    relayed: list[InboundMessage]
    dispatch_missing_new_name: Callable[[], Awaitable[None]] | None
    dispatch_other_event: Callable[[], Awaitable[None]] | None


def _mm_posted(post: dict[str, Any]) -> str:
    return json.dumps(
        {
            "event": "posted",
            "data": {
                "channel_display_name": "Release Train 2026",
                "channel_type": "O",
                "post": json.dumps(post),
            },
        }
    )


def _mm_rename_post(props: dict[str, str]) -> dict[str, Any]:
    return {
        "id": "post-1",
        "channel_id": "chan-1",
        "user_id": "user-1",
        "type": "system_displayname_change",
        "message": "user-1 updated the channel display name",
        "props": props,
    }


async def _mattermost_harness() -> RenameHarness:
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mm", admin_user="admin", admin_password="pw", team_name="team"
        )
    )
    renamed: list[tuple[str, str, str]] = []
    relayed: list[InboundMessage] = []

    async def named(channel_id: str, old: str, new: str) -> None:
        renamed.append((channel_id, old, new))

    async def message(msg: InboundMessage) -> None:
        relayed.append(msg)

    adapter.set_channel_rename_handler(named)
    adapter.set_hold_check(lambda: True)
    adapter._on_message = message
    adapter._main_loop = asyncio.get_running_loop()

    async def dispatch_rename() -> None:
        event = _mm_posted(
            _mm_rename_post(
                {
                    "old_displayname": "Release Train",
                    "new_displayname": "Release Train 2026",
                }
            )
        )
        # Two agents in the channel: two sockets receive the same post.
        await adapter._ws_handler(event, "agent-a")
        await adapter._ws_handler(event, "agent-b")
        await asyncio.sleep(0.05)

    async def dispatch_missing_new_name() -> None:
        await adapter._ws_handler(
            _mm_posted(_mm_rename_post({"old_displayname": "Release Train"})), "agent-a"
        )

    async def dispatch_other_event() -> None:
        post = _mm_rename_post({})
        post["type"] = "system_header_change"
        await adapter._ws_handler(_mm_posted(post), "agent-a")

    return RenameHarness(
        platform="mattermost",
        dispatch_rename=dispatch_rename,
        expected_rename=("chan-1", "Release Train", "Release Train 2026"),
        renamed=renamed,
        relayed=relayed,
        dispatch_missing_new_name=dispatch_missing_new_name,
        dispatch_other_event=dispatch_other_event,
    )


def _slack_adapter() -> tuple[
    SlackAdapter, list[tuple[str, str, str]], list[InboundMessage]
]:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test", app_token="xapp-test", workspace_id="T123"
        )
    )
    adapter.set_tenant_id("tenant-1")
    adapter._bot_user_id = "UBOT"
    adapter._channel_name_cache["C123"] = "payments"
    renamed: list[tuple[str, str, str]] = []
    relayed: list[InboundMessage] = []

    async def named(channel_id: str, old: str, new: str) -> None:
        renamed.append((channel_id, old, new))

    async def message(msg: InboundMessage) -> None:
        relayed.append(msg)

    adapter.set_channel_rename_handler(named)
    adapter._on_message = message
    return adapter, renamed, relayed


def _slack_rename_event(subtype: str, channel: str) -> dict[str, Any]:
    return {
        "event": {
            "type": "message",
            "subtype": subtype,
            "channel": channel,
            "user": "U1",
            "old_name": "payments",
            "name": "payments-squad",
            "text": "renamed the channel from “payments” to “payments-squad”",
            "ts": "1731240000.000100",
        }
    }


async def _slack_harness() -> RenameHarness:
    adapter, renamed, relayed = _slack_adapter()

    async def dispatch_rename() -> None:
        await adapter.dispatch_event(
            envelope_type="events_api",
            payload=_slack_rename_event("channel_name", "C123"),
        )

    async def dispatch_missing_new_name() -> None:
        payload = _slack_rename_event("channel_name", "C123")
        del payload["event"]["name"]
        await adapter.dispatch_event(envelope_type="events_api", payload=payload)

    return RenameHarness(
        platform="slack",
        dispatch_rename=dispatch_rename,
        expected_rename=("C123", "payments", "payments-squad"),
        renamed=renamed,
        relayed=relayed,
        dispatch_missing_new_name=dispatch_missing_new_name,
        dispatch_other_event=None,
    )


def _teams_adapter() -> tuple[TeamsAdapter, list[tuple[str, str, str]]]:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-1",
            team_id="team-1",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
        )
    )
    renamed: list[tuple[str, str, str]] = []

    async def named(channel_id: str, old: str, new: str) -> None:
        renamed.append((channel_id, old, new))

    adapter.set_channel_rename_handler(named)
    return adapter, renamed


def _teams_activity(event_type: str | None, **channel_data: Any) -> dict[str, Any]:
    return {
        "type": "conversationUpdate",
        "id": f"act-{event_type}",
        "conversation": {"id": TEAMS_TEAM, "conversationType": "channel"},
        "channelData": {
            **({"eventType": event_type} if event_type else {}),
            **channel_data,
        },
    }


async def _teams_harness() -> RenameHarness:
    adapter, renamed = _teams_adapter()
    adapter._team_of_channel[TEAMS_CHANNEL] = "team-1"
    adapter._channel_names[TEAMS_CHANNEL] = "Payments"

    async def dispatch_rename() -> None:
        await adapter._dispatch_activity(
            _teams_activity(
                "channelRenamed",
                channel={"id": TEAMS_CHANNEL, "name": "Payments Squad"},
                team={"id": TEAMS_TEAM, "name": "Contoso"},
            )
        )
        assert adapter._channel_names[TEAMS_CHANNEL] == "Payments Squad"

    async def dispatch_other_event() -> None:
        await adapter._dispatch_activity(
            {
                "type": "conversationUpdate",
                "id": "act-join",
                "conversation": {
                    "id": TEAMS_GROUP_CHAT,
                    "conversationType": "personal",
                },
                "membersRemoved": [{"id": "29:someone"}],
                "channelData": {},
            }
        )

    return RenameHarness(
        platform="teams",
        dispatch_rename=dispatch_rename,
        expected_rename=(TEAMS_CHANNEL, "Payments", "Payments Squad"),
        renamed=renamed,
        relayed=[],
        dispatch_missing_new_name=None,
        dispatch_other_event=dispatch_other_event,
    )


_FACTORIES: dict[str, Callable[[], Awaitable[RenameHarness]]] = {
    "mattermost": _mattermost_harness,
    "slack": _slack_harness,
    "teams": _teams_harness,
}


@pytest.mark.parametrize("platform", ["mattermost", "slack", "teams"])
async def test_channel_rename_reaches_handler_once_and_is_not_relayed(
    platform: str,
) -> None:
    harness = await _FACTORIES[platform]()

    await harness.dispatch_rename()

    assert harness.renamed == [harness.expected_rename]
    assert harness.relayed == []


@pytest.mark.parametrize("platform", ["mattermost", "slack"])
async def test_rename_without_new_name_is_skipped_loudly(
    platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    harness = await _FACTORIES[platform]()
    assert harness.dispatch_missing_new_name is not None

    await harness.dispatch_missing_new_name()

    assert harness.renamed == [] and harness.relayed == []
    assert "without a channel or a new name" in caplog.text


@pytest.mark.parametrize("platform", ["mattermost", "teams"])
async def test_non_rename_event_is_ignored(platform: str) -> None:
    harness = await _FACTORIES[platform]()
    assert harness.dispatch_other_event is not None

    await harness.dispatch_other_event()

    assert harness.renamed == [] and harness.relayed == []


# ── Platform-specific rename cases ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("subtype", "channel"),
    [("channel_name", "G456"), ("group_name", "G789")],
)
async def test_slack_private_channel_renames_reach_the_room(
    subtype: str, channel: str
) -> None:
    adapter, renamed, relayed = _slack_adapter()
    await adapter.dispatch_event(
        envelope_type="events_api", payload=_slack_rename_event(subtype, channel)
    )
    assert renamed == [(channel, "payments", "payments-squad")]
    assert relayed == []


async def test_slack_channel_link_shows_new_name_after_rename() -> None:
    adapter, _, _ = _slack_adapter()
    assert adapter.translate_inbound("see <#C123>") == "see #payments"
    await adapter.dispatch_event(
        envelope_type="events_api", payload=_slack_rename_event("channel_name", "C123")
    )
    assert adapter.translate_inbound("see <#C123>") == "see #payments-squad"


async def test_teams_renamed_team_is_reported_as_its_general_channel() -> None:
    adapter, renamed = _teams_adapter()
    await adapter._dispatch_activity(
        _teams_activity(None, team={"id": TEAMS_TEAM, "name": "Contoso"})
    )
    await adapter._dispatch_activity(
        _teams_activity("teamRenamed", team={"id": TEAMS_TEAM, "name": "Contoso Ltd"})
    )
    assert renamed == [(TEAMS_TEAM, "Contoso", "Contoso Ltd")]


async def test_teams_team_renamed_before_old_name_seen_is_not_followed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, renamed = _teams_adapter()
    await adapter._dispatch_activity(
        _teams_activity("teamRenamed", team={"id": TEAMS_TEAM, "name": "Contoso Ltd"})
    )
    assert renamed == []
    assert "before Switch learned its old name" in caplog.text
    await adapter._dispatch_activity(
        {
            **_teams_activity(
                "teamRenamed", team={"id": TEAMS_TEAM, "name": "Contoso Group"}
            ),
            "id": "act-2",
        }
    )
    assert renamed == [(TEAMS_TEAM, "Contoso Ltd", "Contoso Group")]


async def test_teams_group_chat_with_new_topic_reaches_the_room() -> None:
    adapter, renamed = _teams_adapter()
    await adapter._dispatch_activity(
        {
            "type": "conversationUpdate",
            "id": "act-topic",
            "topicName": "Launch crew",
            "conversation": {
                "id": TEAMS_GROUP_CHAT,
                "conversationType": "groupChat",
            },
            "channelData": {"tenant": {"id": "tenant-1"}},
        }
    )
    assert renamed == [(TEAMS_GROUP_CHAT, "", "Launch crew")]

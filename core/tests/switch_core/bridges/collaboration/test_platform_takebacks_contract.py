"""Shared platform-takebacks contract across Discord, Mattermost, and Teams.

Every platform adapter that receives message deletions, message edits, and
channel removals must report them to the bridge core as `InboundMessageDeleted`,
`InboundMessageEdited`, and `InboundChannelRemoved`, ignore non-edit updates and
its own bot's edits, and log handler failures instead of raising them out of
the inbound event loop.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from switch_core.bridges.collaboration.models import (
    InboundChannelRemoved,
    InboundMessageDeleted,
    InboundMessageEdited,
)

from .test_discord_takebacks import (
    BOT_USER_ID as DISCORD_BOT_USER_ID,
)
from .test_discord_takebacks import (
    BRIDGE_WEBHOOK_ID as DISCORD_BRIDGE_WEBHOOK_ID,
)
from .test_discord_takebacks import (
    CHANNEL_ID as DISCORD_CHANNEL_ID,
)
from .test_discord_takebacks import (
    OTHER_GUILD_ID as DISCORD_OTHER_GUILD_ID,
)
from .test_discord_takebacks import (
    _adapter as discord_adapter,
)
from .test_discord_takebacks import (
    _Channel as DiscordChannel,
)
from .test_discord_takebacks import (
    _delete as discord_delete,
)
from .test_discord_takebacks import (
    _edit as discord_edit,
)
from .test_discord_takebacks import (
    _events as discord_events,
)
from .test_discord_takebacks import (
    _Message as DiscordMessage,
)
from .test_mattermost_platform_takebacks import (
    _BRIDGE_BOT as MM_BRIDGE_BOT,
)
from .test_mattermost_platform_takebacks import (
    _adapter as mm_adapter,
)
from .test_mattermost_platform_takebacks import (
    _channel_deleted as mm_channel_deleted,
)
from .test_mattermost_platform_takebacks import (
    _deliver as mm_deliver,
)
from .test_mattermost_platform_takebacks import (
    _post_event as mm_post_event,
)
from .test_teams_capture import _FakeGraph, _FakeRequest
from .test_teams_platform_takebacks import (
    CHANNEL as TEAMS_CHANNEL,
)
from .test_teams_platform_takebacks import (
    _activity as teams_activity,
)
from .test_teams_platform_takebacks import (
    _message as teams_message,
)
from .test_teams_platform_takebacks import (
    _notification as teams_notification,
)
from .test_teams_platform_takebacks import (
    _setup as teams_setup,
)

PLATFORMS = ("discord", "mattermost", "teams")


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_deleted_post_is_reported(platform: str) -> None:
    if platform == "discord":
        adapter, captured = discord_adapter([DiscordChannel()])
        await adapter.dispatch_message_delete(discord_delete(1000))
        assert captured.deleted == [
            InboundMessageDeleted(
                channel_id=str(DISCORD_CHANNEL_ID),
                message_ref=f"{DISCORD_CHANNEL_ID}:1000",
            )
        ]
    elif platform == "mattermost":
        adapter, takebacks = await mm_adapter({})
        await mm_deliver(adapter, mm_post_event("post_deleted"))
        await mm_deliver(adapter, mm_post_event("post_deleted"))
        assert takebacks.deleted == [
            InboundMessageDeleted(channel_id="chan-1", message_ref="post-1")
        ]
    else:
        adapter, cert, reports, captured = teams_setup()
        await adapter.receive_notification(
            teams_notification(
                "updated",
                teams_message("m1", deletedDateTime="2026-01-01T00:00:00Z"),
                cert,
            )
        )
        assert reports.deleted == [
            InboundMessageDeleted(channel_id=TEAMS_CHANNEL, message_ref="m1")
        ]
        assert captured == []


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_edited_post_reports_new_words(platform: str) -> None:
    if platform == "discord":
        adapter, captured = discord_adapter([DiscordChannel()])
        await adapter.dispatch_message_edit(
            discord_edit(
                DiscordMessage(DiscordChannel(), content="new words"),
                cached_content="old words",
            )
        )
        assert captured.edited == [
            InboundMessageEdited(
                channel_id=str(DISCORD_CHANNEL_ID),
                message_ref=f"{DISCORD_CHANNEL_ID}:1000",
                content="new words",
            )
        ]
    elif platform == "mattermost":
        adapter, takebacks = await mm_adapter({})
        await mm_deliver(adapter, mm_post_event("post_edited", message="hi", edit_at=1))
        await mm_deliver(adapter, mm_post_event("post_edited", message="hi", edit_at=1))
        await mm_deliver(
            adapter, mm_post_event("post_edited", message="hey", edit_at=2)
        )
        assert takebacks.edited == [
            InboundMessageEdited(
                channel_id="chan-1", message_ref="post-1", content="hi"
            ),
            InboundMessageEdited(
                channel_id="chan-1", message_ref="post-1", content="hey"
            ),
        ]
    else:
        adapter, cert, reports, captured = teams_setup()
        await adapter.receive_notification(
            teams_notification(
                "updated",
                teams_message(
                    "never-seen",
                    lastEditedDateTime="2026-01-01T00:00:00Z",
                    body={"contentType": "html", "content": "<p>new <b>words</b></p>"},
                ),
                cert,
            )
        )
        assert captured == []
        assert reports.edited == [
            InboundMessageEdited(
                channel_id=TEAMS_CHANNEL,
                message_ref="never-seen",
                content="new words",
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_non_edit_update_is_ignored(platform: str) -> None:
    if platform == "discord":
        adapter, captured = discord_adapter([DiscordChannel()])
        await adapter.dispatch_message_edit(
            discord_edit(DiscordMessage(DiscordChannel(), edited_at=None))
        )
        assert captured.edited == []
    elif platform == "mattermost":
        adapter, takebacks = await mm_adapter({})
        await mm_deliver(adapter, mm_post_event("post_edited", edit_at=0))
        assert takebacks.edited == []
    else:
        adapter, cert, reports, captured = teams_setup()
        await adapter.receive_notification(
            teams_notification(
                "updated",
                teams_message("m5", reactions=[{"reactionType": "like"}]),
                cert,
            )
        )
        assert reports.edited == [] and reports.deleted == [] and captured == []


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_own_bot_edit_is_ignored(platform: str) -> None:
    if platform == "discord":
        adapter, captured = discord_adapter([DiscordChannel()])
        await adapter.dispatch_message_edit(
            discord_edit(
                DiscordMessage(DiscordChannel(), author_id=DISCORD_BOT_USER_ID)
            )
        )
        await adapter.dispatch_message_edit(
            discord_edit(
                DiscordMessage(DiscordChannel(), webhook_id=DISCORD_BRIDGE_WEBHOOK_ID)
            )
        )
        assert captured.edited == []
    elif platform == "mattermost":
        adapter, takebacks = await mm_adapter({})
        await mm_deliver(
            adapter, mm_post_event("post_edited", edit_at=1, user_id=MM_BRIDGE_BOT)
        )
        await mm_deliver(
            adapter,
            mm_post_event("post_edited", edit_at=1, type="system_join_channel"),
        )
        assert takebacks.edited == []
    else:
        adapter, cert, reports, _ = teams_setup()
        own = {"application": {"id": "app-123", "displayName": "Switch"}}
        await adapter.receive_notification(
            teams_notification(
                "updated",
                teams_message(
                    "m7",
                    **{"from": own, "lastEditedDateTime": "2026-01-01T00:00:00Z"},
                ),
                cert,
            )
        )
        assert reports.edited == []


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_deleted_channel_is_reported_deleted(platform: str) -> None:
    if platform == "discord":
        adapter, captured = discord_adapter([])
        await adapter.dispatch_channel_delete(DiscordChannel())  # type: ignore[arg-type]
        await adapter.dispatch_channel_delete(
            DiscordChannel(guild_id=DISCORD_OTHER_GUILD_ID)
        )  # type: ignore[arg-type]
        assert captured.removed == [
            InboundChannelRemoved(channel_id=str(DISCORD_CHANNEL_ID), deleted=True)
        ]
    elif platform == "mattermost":
        adapter, takebacks = await mm_adapter({})
        await mm_deliver(adapter, mm_channel_deleted("chan-1"))
        assert takebacks.removed == [
            InboundChannelRemoved(channel_id="chan-1", deleted=True)
        ]
    else:
        adapter, _, reports, _ = teams_setup()
        fake = _FakeGraph()
        adapter._graph = fake  # type: ignore[assignment]
        adapter._subscriptions[TEAMS_CHANNEL] = "SUB-C"
        adapter._capture_wanted.add(TEAMS_CHANNEL)
        await adapter._dispatch_activity(
            {
                "type": "conversationUpdate",
                "serviceUrl": "https://smba.trafficmanager.net/amer/",
                "conversation": {
                    "id": "19:general@thread.tacv2",
                    "conversationType": "channel",
                },
                "channelData": {
                    "eventType": "channelDeleted",
                    "channel": {"id": TEAMS_CHANNEL, "name": "gone"},
                    "team": {"id": "19:general@thread.tacv2"},
                },
            }
        )
        assert reports.removed == [
            InboundChannelRemoved(channel_id=TEAMS_CHANNEL, deleted=True)
        ]
        assert fake.deleted == ["SUB-C"]
        assert TEAMS_CHANNEL not in adapter._capture_wanted


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_failing_handler_is_logged_not_raised(
    platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    if platform == "discord":
        adapter, _ = discord_adapter([DiscordChannel()])

        async def on_deleted(event: InboundMessageDeleted) -> None:
            raise RuntimeError("database down")

        adapter.set_takeback_handlers(
            on_message_deleted=on_deleted,
            on_message_edited=on_deleted,  # type: ignore[arg-type]
            on_channel_removed=on_deleted,  # type: ignore[arg-type]
        )
        connection = adapter._require_connection()
        connection.set_takeback_handlers(
            on_message_delete=adapter.dispatch_message_delete,
            on_bulk_message_delete=adapter.dispatch_bulk_message_delete,
            on_message_edit=adapter.dispatch_message_edit,
            on_channel_delete=adapter.dispatch_channel_delete,
            on_thread_delete=adapter.dispatch_thread_delete,
        )
        with caplog.at_level(logging.ERROR):
            await discord_events(connection)["on_raw_message_delete"](
                discord_delete(1000)
            )
        assert "Failed to handle a Discord message deletion" in caplog.text
        assert "database down" in caplog.text
    elif platform == "mattermost":
        adapter, _ = await mm_adapter({})

        async def fail(event: InboundMessageDeleted) -> None:
            raise RuntimeError("store unavailable")

        adapter._on_message_deleted = fail
        with caplog.at_level(logging.ERROR):
            await mm_deliver(adapter, mm_post_event("post_deleted"))
        assert any("store unavailable" in r.getMessage() for r in caplog.records)
    else:
        adapter, _, _, _ = teams_setup()
        caplog.set_level(logging.ERROR)

        async def _raise(event: InboundMessageDeleted) -> None:
            raise RuntimeError("boom")

        adapter._on_message_deleted = _raise
        resp: Any = await adapter._handle_http_messages(
            _FakeRequest(body=teams_activity("messageDelete", "m14"))  # type: ignore[arg-type]
        )
        assert resp.status == 200
        assert "Failed to handle inbound Teams activity" in caplog.text

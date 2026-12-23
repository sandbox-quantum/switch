"""What is taken back on Mattermost reaches the bridge: a post deleted or
edited, a channel archived or deleted for good. Every agent bot's socket
receives the event, and each is reported once."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from mattermostdriver.exceptions import ResourceNotFound

from switch_core.bridges.collaboration.mattermost.adapter import (
    MattermostAdapter,
    MattermostConnectionConfig,
)
from switch_core.bridges.collaboration.models import (
    InboundChannelRemoved,
    InboundMessageDeleted,
    InboundMessageEdited,
)

_BRIDGE_BOT = "bridge-bot-id"


class _Channels:
    def __init__(self, channels: dict[str, dict[str, Any]]) -> None:
        self._channels = channels

    def get_channel(self, channel_id: str) -> dict[str, Any]:
        if channel_id not in self._channels:
            raise ResourceNotFound("not found")
        return self._channels[channel_id]


class _Takebacks:
    def __init__(self) -> None:
        self.deleted: list[InboundMessageDeleted] = []
        self.edited: list[InboundMessageEdited] = []
        self.removed: list[InboundChannelRemoved] = []

    async def on_deleted(self, event: InboundMessageDeleted) -> None:
        self.deleted.append(event)

    async def on_edited(self, event: InboundMessageEdited) -> None:
        self.edited.append(event)

    async def on_removed(self, event: InboundChannelRemoved) -> None:
        self.removed.append(event)


async def _adapter(
    channels: dict[str, dict[str, Any]],
) -> tuple[MattermostAdapter, _Takebacks]:
    adapter = MattermostAdapter(
        config=MattermostConnectionConfig(
            url="http://mm", admin_user="admin", admin_password="pw", team_name="team"
        )
    )
    takebacks = _Takebacks()
    adapter.set_takeback_handlers(
        on_message_deleted=takebacks.on_deleted,
        on_message_edited=takebacks.on_edited,
        on_channel_removed=takebacks.on_removed,
    )
    adapter._bridge_bot_ids.add(_BRIDGE_BOT)
    adapter._admin_driver = type("_Driver", (), {"channels": _Channels(channels)})()  # type: ignore[assignment]
    adapter._main_loop = asyncio.get_running_loop()
    return adapter, takebacks


async def _deliver(adapter: MattermostAdapter, event: dict[str, Any]) -> None:
    await adapter._ws_handler(json.dumps(event), "some-agent")
    current = asyncio.current_task()
    await asyncio.sleep(0)
    while True:
        pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)


def _post_event(event_type: str, **post: Any) -> dict[str, Any]:
    body = {
        "id": "post-1",
        "channel_id": "chan-1",
        "user_id": "user-1",
        "message": "hello",
        "type": "",
        "edit_at": 0,
    }
    body.update(post)
    return {
        "event": event_type,
        "data": {"post": json.dumps(body)},
        "broadcast": {"channel_id": body["channel_id"]},
    }


def _channel_deleted(channel_id: str) -> dict[str, Any]:
    return {
        "event": "channel_deleted",
        "data": {"channel_id": channel_id, "delete_at": 1700000000000},
        "broadcast": {"team_id": "team-1"},
    }


@pytest.mark.asyncio
async def test_an_archived_channel_is_reported_as_not_deleted() -> None:
    adapter, takebacks = await _adapter(
        {"chan-1": {"id": "chan-1", "delete_at": 1700000000000}}
    )

    await _deliver(adapter, _channel_deleted("chan-1"))
    await _deliver(adapter, _channel_deleted("chan-1"))

    assert takebacks.removed == [
        InboundChannelRemoved(channel_id="chan-1", deleted=False)
    ]


@pytest.mark.asyncio
async def test_a_channel_restored_before_it_is_checked_is_not_reported() -> None:
    adapter, takebacks = await _adapter({"chan-1": {"id": "chan-1", "delete_at": 0}})

    await _deliver(adapter, _channel_deleted("chan-1"))

    assert takebacks.removed == []

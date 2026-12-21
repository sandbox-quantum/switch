"""What a Teams chat or channel is taught when Switch sees only mentions of
the app there.

The app asks for no permission to read a whole group chat, so Teams hands
the bot a group chat's message only when it @mentions the app: a typed
`!command` or a tag of an agent alone never arrives. A channel is read in
full through its Graph subscription, except while that capture has failed or
waits for Switch to be added to the channel's team. Where only mentions
arrive, the greeting and the no-agents notice say to mention the app.
"""

from __future__ import annotations

import asyncio
from typing import Any

from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)

_CHANNEL = "19:abc@thread.tacv2"
_GROUP_CHAT = "19:groupchat@thread.v2"
_PERSONAL = "a:1personal"

GREETING = "Hey there! Tag @reviewer if you need me."


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _adapter() -> TeamsAdapter:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-9",
            team_id="team-7",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
        )
    )
    adapter._channel_type[_CHANNEL] = "channel_public"
    adapter._channel_type[_GROUP_CHAT] = "group"
    adapter._channel_type[_PERSONAL] = "direct"
    return adapter


def test_a_group_chat_not_yet_heard_from_is_told_by_its_id() -> None:
    """After a restart a chat's type is learned again only when it speaks."""
    adapter = _adapter()
    del adapter._channel_type[_GROUP_CHAT]

    assert _run(adapter.sees_only_replies_and_commands(_GROUP_CHAT)) is True
    assert _run(adapter.sees_only_replies_and_commands("a:1unknown")) is False


def test_a_channel_whose_capture_failed_hears_only_mentions() -> None:
    adapter = _adapter()
    adapter._capture_failures[_CHANNEL] = "team id unknown"

    assert _run(adapter.sees_only_replies_and_commands(_CHANNEL)) is True


def test_a_channel_waiting_for_switch_in_its_team_hears_only_mentions() -> None:
    adapter = _adapter()
    adapter._capture_parked[_CHANNEL] = "team-7"

    assert _run(adapter.sees_only_replies_and_commands(_CHANNEL)) is True

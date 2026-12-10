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

from switch_core.bridges.collaboration.collaboration_core import _no_agents_notice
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


def test_a_group_chat_hears_only_mentions_of_the_app() -> None:
    assert _run(_adapter().sees_only_replies_and_commands(_GROUP_CHAT)) is True


def test_a_group_chat_not_yet_heard_from_is_told_by_its_id() -> None:
    """After a restart a chat's type is learned again only when it speaks."""
    adapter = _adapter()
    del adapter._channel_type[_GROUP_CHAT]

    assert _run(adapter.sees_only_replies_and_commands(_GROUP_CHAT)) is True
    assert _run(adapter.sees_only_replies_and_commands("a:1unknown")) is False


def test_a_personal_chat_and_a_captured_channel_hear_everything() -> None:
    adapter = _adapter()

    assert _run(adapter.sees_only_replies_and_commands(_PERSONAL)) is False
    assert _run(adapter.sees_only_replies_and_commands(_CHANNEL)) is False


def test_a_channel_whose_capture_failed_hears_only_mentions() -> None:
    adapter = _adapter()
    adapter._capture_failures[_CHANNEL] = "team id unknown"

    assert _run(adapter.sees_only_replies_and_commands(_CHANNEL)) is True


def test_a_channel_waiting_for_switch_in_its_team_hears_only_mentions() -> None:
    adapter = _adapter()
    adapter._capture_parked[_CHANNEL] = "team-7"

    assert _run(adapter.sees_only_replies_and_commands(_CHANNEL)) is True


def test_the_greeting_says_to_mention_the_app_with_the_agent() -> None:
    greeting = _run(_adapter().agent_greeting(_GROUP_CHAT, "reviewer", GREETING))

    assert greeting == (
        "Hi! I'm reviewer. Switch only sees messages here that mention the "
        "Switch app, so mention the Switch app and @reviewer together when you "
        "need me."
    )


def test_the_greeting_keeps_its_words_where_every_message_arrives() -> None:
    adapter = _adapter()

    for channel in (_CHANNEL, _PERSONAL):
        assert _run(adapter.agent_greeting(channel, "reviewer", GREETING)) == GREETING


def test_the_no_agents_notice_says_to_mention_the_app() -> None:
    """Not Telegram's "reply to its messages": a reply that does not mention
    the app does not reach Switch in a Teams group chat either."""
    adapter = _adapter()

    for slash_hint in (adapter.slash_invite_hint(_GROUP_CHAT), None):
        notice = _no_agents_notice(slash_hint, adapter.replies_and_commands_hint())

        assert "mention the Switch app and type `!invite-agent @agent-name`" in notice
        assert "together with the agent's @name" in notice
        assert "reply to its messages" not in notice
        assert "@-mention it here and it'll pick up" not in notice

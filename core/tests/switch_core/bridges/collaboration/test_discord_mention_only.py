"""What a Discord server is taught when Switch cannot read its messages.

The distributed app's shared connection goes without the message-content
intent until the app is approved for it (`discord_app_message_content`). Then
Discord sends the text of a server message only when it mentions the bot or
replies to one of the bot's own posts: a typed `!command`, a mention of an
agent's role and a reply to an agent's (webhook) message all arrive empty.
What reaches Switch is a message that mentions the bot, and a slash command,
so that is what the greeting, the no-agents notice and `!help` say.
"""

from __future__ import annotations

import asyncio
from typing import Any

import discord

from switch_core.bridges.collaboration.collaboration_core import _no_agents_notice
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.discord.connection import DiscordConnection
from switch_core.bridges.collaboration.discord.gateway import DiscordGatewayClient

GUILD_ID = 900
CHANNEL_ID = 100
BOT_USER_ID = 42
AGENT_ROLE_ID = 7001

GREETING = "Hey there! Tag @reviewer if you need me."


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Channel:
    def __init__(self) -> None:
        self.id = CHANNEL_ID
        self.guild = type("_Guild", (), {"id": GUILD_ID})()
        self.sent: list[str] = []

    async def send(self, content: str, **kwargs: Any) -> Any:
        self.sent.append(content)
        return type("_Sent", (), {"id": 500 + len(self.sent), "channel": self})()


class _Client:
    def __init__(self, channel: _Channel) -> None:
        self._channel = channel

    def get_channel(self, channel_id: int) -> Any:
        return self._channel if channel_id == CHANNEL_ID else None

    def get_guild(self, guild_id: int) -> Any:
        return None


def _shared_adapter(*, message_content: bool) -> tuple[DiscordAdapter, _Channel]:
    """A distributed-app bridge attached to a shared connection built the way
    the gateway builds it."""
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(guild_id=str(GUILD_ID), event_delivery="shared")
    )
    adapter.set_feature_flags({})
    connection = DiscordConnection(
        bot_token="token",
        intents=DiscordGatewayClient._build_intents(message_content, False),
        command_guild_id=None,
        cache_members=False,
    )
    connection._bot_user_id = BOT_USER_ID
    channel = _Channel()
    connection._client = _Client(channel)  # type: ignore[assignment]
    adapter.attach_shared_connection(connection)
    return adapter, channel


def _own_adapter() -> DiscordAdapter:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    adapter.set_feature_flags({})
    assert adapter._connection is not None
    adapter._connection._bot_user_id = BOT_USER_ID
    return adapter


def test_the_shared_connection_without_the_intent_hears_only_mentions() -> None:
    adapter, _ = _shared_adapter(message_content=False)
    assert _run(adapter.sees_only_replies_and_commands(str(CHANNEL_ID))) is True


def test_an_approved_shared_connection_hears_everything() -> None:
    adapter, _ = _shared_adapter(message_content=True)
    assert _run(adapter.sees_only_replies_and_commands(str(CHANNEL_ID))) is False


def test_a_self_registered_bridge_hears_everything() -> None:
    """Its own connection always asks for message content."""
    assert _run(_own_adapter().sees_only_replies_and_commands(str(CHANNEL_ID))) is False


def test_the_greeting_says_to_mention_the_bot_with_the_agent() -> None:
    """A mention of the agent's role alone arrives with no text, so "tag
    @reviewer" would teach the one form that never reaches it."""
    adapter, _ = _shared_adapter(message_content=False)
    adapter._agent_role_ids["reviewer"] = AGENT_ROLE_ID

    greeting = _run(adapter.agent_greeting(str(CHANNEL_ID), "reviewer", GREETING))

    assert greeting != GREETING
    assert f"mention <@{BOT_USER_ID}> and @reviewer together" in greeting
    # As posted: the bot's own mention stays live (it notifies nobody) and the
    # agent's name becomes its role pill, the two things to pick from `@`.
    rendered = adapter.translate_outbound(greeting)
    assert f"<@{BOT_USER_ID}>" in rendered
    assert f"<@&{AGENT_ROLE_ID}>" in rendered


def test_the_greeting_keeps_its_words_where_every_message_arrives() -> None:
    """Only the pointer to the Apps menu is added: the one place a channel is
    told where a finished turn's activity went."""
    hint = "When I'm done, right-click your message → Apps → View activity"
    adapter, _ = _shared_adapter(message_content=True)
    shared = _run(adapter.agent_greeting(str(CHANNEL_ID), "reviewer", GREETING))
    own = _run(_own_adapter().agent_greeting(str(CHANNEL_ID), "reviewer", GREETING))

    for greeting in (shared, own):
        assert greeting.startswith(f"{GREETING} ")
        assert hint in greeting


def test_the_mention_only_greeting_points_to_the_apps_menu_too() -> None:
    adapter, _ = _shared_adapter(message_content=False)
    greeting = _run(adapter.agent_greeting(str(CHANNEL_ID), "reviewer", GREETING))

    assert "right-click your message → Apps → View activity" in greeting


def test_the_no_agents_notice_offers_the_slash_command_and_the_bot_mention() -> None:
    """Not Telegram's "reply to its messages": a reply to an agent's post is a
    reply to a webhook, which does not carry the text through either."""
    adapter, _ = _shared_adapter(message_content=False)

    notice = _no_agents_notice(
        adapter.slash_invite_hint(), adapter.replies_and_commands_hint()
    )

    assert "`/invite-agent agent:agent-name`" in notice
    assert "!invite-agent" not in notice
    assert f"mention <@{BOT_USER_ID}> together with the agent's @name" in notice
    assert "reply to its messages" not in notice


def test_help_and_notices_name_the_slash_command() -> None:
    """`!help` is answered in the room for every platform; on a server where a
    typed command never arrives, the bridge shows each as the slash command."""
    adapter, channel = _shared_adapter(message_content=False)

    _run(
        adapter.admin_message(
            str(CHANNEL_ID),
            "**Available commands:**\n"
            "- `!help` — Show this list of commands.\n"
            "- `!reset` — Reset a targeted agent's session. Usage: "
            "`!reset @agent-name`.",
        )
    )

    sent = channel.sent[0]
    assert "`/help`" in sent
    assert "`/reset target:agent-name`" in sent
    assert "`!" not in sent


def test_typed_commands_are_kept_where_they_arrive() -> None:
    adapter, channel = _shared_adapter(message_content=True)

    _run(adapter.admin_message(str(CHANNEL_ID), "Run `!list-agents` to see them."))

    assert "`!list-agents`" in channel.sent[0]


def test_a_direct_message_is_answered_in_discord_s_own_words() -> None:
    """Not Telegram's "add one to a group and reply to its messages", and not
    a bare "this isn't where you talk to agents" in the chat the bot itself
    sends link prompts to."""
    adapter = _own_adapter()

    for command in (None, "start", "invite-agent"):
        notice = adapter.lobby_notice(command)
        assert "link prompts" in notice
        assert "server" in notice
        assert "group" not in notice
        assert "reply to its messages" not in notice


def test_the_shared_connection_asks_discord_for_no_direct_messages() -> None:
    """Why the lobby notice is a self-registered bridge's alone."""
    intents = DiscordGatewayClient._build_intents(False, False)
    assert intents.dm_messages is False
    assert intents.message_content is False
    # Reactions in a guild, for product telemetry; never a direct message's.
    assert intents == discord.Intents(
        guilds=True, guild_messages=True, guild_reactions=True
    )

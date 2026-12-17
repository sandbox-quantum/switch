"""Shared behavioral contract suite for collaboration `PlatformAdapter`s.

Every `PlatformAdapter` translates platform-native inbound events into the same
normalized `InboundMessage` / `InboundCommand` contract and preserves plain text
across `translate_outbound` / `translate_inbound`. Testing those shared
invariants once — parameterized across adapters — keeps per-adapter test files
focused on platform-specific quirks instead of repeating identical assertions.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from hypothesis import given, settings
from hypothesis import strategies as st

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.google_chat.adapter import (
    GoogleChatAdapter,
    GoogleChatConnectionConfig,
)
from switch_core.bridges.collaboration.models import InboundCommand, InboundMessage
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)
from switch_core.bridges.collaboration.telegram.adapter import (
    TelegramAdapter,
    TelegramConnectionConfig,
)

from .agent_senders import every_sender_an_agent


@dataclass
class AdapterContractHarness:
    """Thin per-adapter driver over each adapter's real inbound entrypoint."""

    name: str
    adapter: PlatformAdapter
    messages: list[InboundMessage]
    commands: list[InboundCommand]

    # Expected normalized identifiers for the standard inbound fixtures.
    channel_id: str
    channel_type: str
    channel_name: str | None
    sender_id: str
    sender_name: str
    expected_self_mention_token: str
    expected_top_level_ref: str
    expected_reply_ref: str
    expected_reply_root_id: str
    expected_command_channel_id: str
    expected_command_ref: str

    # Actions that feed real platform-native events into the adapter.
    send_top_level: Callable[[str], Awaitable[None]]
    send_reply: Callable[[str], Awaitable[None]]
    send_self_mention: Callable[[str], Awaitable[None]]
    send_other_mention: Callable[[str], Awaitable[None]]
    send_command: Callable[[str], Awaitable[None]]
    send_own_bot: Callable[[], Awaitable[None]] | None
    send_duplicate: Callable[[], Awaitable[None]] | None

    # Optional expected content override when a platform transforms mention markup
    # (e.g. Teams `<at>Switch Bot</at>` -> `@Switch Bot`, Google Chat `argumentText`).
    expected_self_mention_content: str | None = None
    expected_command_channel_type: str | None = None
    expected_command_root_id: str | None = None


# ── Slack harness ────────────────────────────────────────────────────────────


def _slack_harness() -> AdapterContractHarness:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="placeholder-slack-bot",
            app_token="placeholder-slack-app",
            workspace_id="T123",
        )
    )
    every_sender_an_agent(adapter)
    adapter.set_tenant_id("tenant-1")
    adapter._bot_user_id = "UBOT"
    adapter._bot_id = "BSELF"
    adapter._channel_name_cache["C123"] = "general"

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    adapter._on_message = on_message
    adapter._on_command = on_command

    async def send_top_level(text: str) -> None:
        # Slack sets thread_ts == ts on a thread's own root; treat it as top-level.
        await adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "100.1",
                "thread_ts": "100.1",
                "user": "U1",
                "text": text,
                "channel_type": "channel",
            }
        )

    async def send_reply(text: str) -> None:
        await adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "200.2",
                "thread_ts": "100.1",
                "user": "U1",
                "text": text,
                "channel_type": "channel",
            }
        )

    async def send_self_mention(body: str) -> None:
        await adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "500.5",
                "user": "U1",
                "text": f"hey <@UBOT> {body}",
                "channel_type": "channel",
            }
        )

    async def send_other_mention(body: str) -> None:
        await adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "500.6",
                "user": "U1",
                "text": f"hey <@U999> {body}",
                "channel_type": "channel",
            }
        )

    next_slack_ts = 300

    async def send_command(text: str) -> None:
        nonlocal next_slack_ts
        next_slack_ts += 1
        await adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": f"{next_slack_ts}.3",
                "user": "U1",
                "text": text,
                "channel_type": "channel",
            }
        )

    async def send_own_bot() -> None:
        await adapter._handle_message_event(
            {
                "channel": "C123",
                "ts": "600.7",
                "text": "bridged echo",
                "channel_type": "channel",
                "subtype": "bot_message",
                "bot_id": "BSELF",
            }
        )

    async def send_duplicate() -> None:
        event = {
            "channel": "C123",
            "ts": "700.7",
            "user": "U1",
            "text": "once",
            "channel_type": "channel",
        }
        await adapter._handle_message_event(event)
        await adapter._handle_message_event(event)

    return AdapterContractHarness(
        name="slack",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id="C123",
        channel_type="channel_public",
        channel_name="general",
        sender_id="U1",
        sender_name="U1",
        expected_self_mention_token="UBOT",
        expected_top_level_ref="C123:100.1",
        expected_reply_ref="C123:200.2",
        expected_reply_root_id="C123:100.1",
        expected_command_channel_id="C123",
        expected_command_ref="C123:301.3",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
    )


# ── Discord harness ──────────────────────────────────────────────────────────


class _DiscordRole:
    pass


class _DiscordGuild:
    def __init__(self, guild_id: int) -> None:
        self.id = guild_id
        self.default_role = _DiscordRole()


class _DiscordOverwrite:
    def __init__(self, view_channel: bool | None) -> None:
        self.view_channel = view_channel


class _DiscordChannel:
    def __init__(self, channel_id: int, guild: _DiscordGuild, name: str) -> None:
        self.id = channel_id
        self.guild = guild
        self.name = name

    def overwrites_for(self, role: Any) -> _DiscordOverwrite:
        return _DiscordOverwrite(True)


class _DiscordThread:
    def __init__(self, parent: _DiscordChannel, thread_id: int) -> None:
        self.id = thread_id
        self.parent = parent
        self.parent_id = parent.id
        self.guild = parent.guild
        self.name = "a thread"


class _DiscordAuthor:
    def __init__(self, user_id: int, name: str, *, bot: bool = False) -> None:
        self.id = user_id
        self.name = name
        self.bot = bot


class _DiscordGatewayMessage:
    def __init__(
        self,
        *,
        channel: Any,
        content: str,
        author: _DiscordAuthor,
        message_id: int,
    ) -> None:
        self.id = message_id
        self.channel = channel
        self.guild = channel.guild
        self.author = author
        self.content = content
        self.webhook_id = None
        self.type = discord.MessageType.default
        self.attachments: list[Any] = []


def _discord_harness() -> AdapterContractHarness:
    guild_id = 900
    channel_id = 100
    bot_user_id = 42
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(
            bot_token="placeholder-discord-token",
            guild_id=str(guild_id),
        )
    )
    every_sender_an_agent(adapter)
    adapter.set_feature_flags({})
    adapter._connection._bot_user_id = bot_user_id
    adapter.set_third_party_avatars(True)

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    adapter._on_message = on_message
    adapter._on_command = on_command

    guild = _DiscordGuild(guild_id)
    channel = _DiscordChannel(channel_id, guild, "general")
    thread = _DiscordThread(parent=channel, thread_id=2000)
    human = _DiscordAuthor(7, "louis")
    next_id = 1000

    def alloc_id() -> int:
        nonlocal next_id
        current = next_id
        next_id += 1
        return current

    async def send_top_level(text: str) -> None:
        await adapter._handle_message(
            _DiscordGatewayMessage(
                channel=channel, content=text, author=human, message_id=1000
            )
        )

    async def send_reply(text: str) -> None:
        await adapter._handle_message(
            _DiscordGatewayMessage(
                channel=thread, content=text, author=human, message_id=2001
            )
        )

    async def send_self_mention(body: str) -> None:
        # Exercise Discord's `<@!ID>` nickname mention form.
        await adapter._handle_message(
            _DiscordGatewayMessage(
                channel=channel,
                content=f"hey <@!{bot_user_id}> {body}",
                author=human,
                message_id=alloc_id(),
            )
        )

    async def send_other_mention(body: str) -> None:
        await adapter._handle_message(
            _DiscordGatewayMessage(
                channel=channel,
                content=f"hey <@999> {body}",
                author=human,
                message_id=alloc_id(),
            )
        )

    next_command_id = 3000

    async def send_command(text: str) -> None:
        nonlocal next_command_id
        next_command_id += 1
        await adapter._handle_message(
            _DiscordGatewayMessage(
                channel=thread, content=text, author=human, message_id=next_command_id
            )
        )

    async def send_own_bot() -> None:
        await adapter._handle_message(
            _DiscordGatewayMessage(
                channel=channel,
                content="echo",
                author=_DiscordAuthor(bot_user_id, "switch-bot", bot=True),
                message_id=alloc_id(),
            )
        )

    async def send_duplicate() -> None:
        msg = _DiscordGatewayMessage(
            channel=channel, content="once", author=human, message_id=5005
        )
        await adapter._handle_message(msg)
        await adapter._handle_message(msg)

    return AdapterContractHarness(
        name="discord",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=str(channel_id),
        channel_type="channel_public",
        channel_name="general",
        sender_id="7",
        sender_name="louis",
        expected_self_mention_token=str(bot_user_id),
        expected_top_level_ref=f"{channel_id}:1000",
        expected_reply_ref="2000:2001",
        expected_reply_root_id=f"{channel_id}:2000",
        expected_command_channel_id=str(channel_id),
        expected_command_ref="2000:3001",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
        expected_command_root_id=f"{channel_id}:2000",
    )


# ── Teams harness ────────────────────────────────────────────────────────────


def _teams_harness() -> AdapterContractHarness:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="placeholder-teams-secret",
            tenant_id="tenant-1",
            team_id="team-1",
            public_base_url="https://switch.example",
            client_state="placeholder-client-state",
        )
    )
    every_sender_an_agent(adapter)
    adapter.set_third_party_avatars(True)
    channel_id = "19:abc@thread.tacv2"
    adapter._channel_type[channel_id] = "channel_public"

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    adapter._on_message = on_message
    adapter._on_command = on_command

    async def send_top_level(text: str) -> None:
        await adapter._dispatch_activity(
            {
                "type": "message",
                "id": "100",
                "serviceUrl": "https://smba.example/amer/",
                "text": text,
                "from": {"aadObjectId": "aad-1", "name": "Alice"},
                "conversation": {
                    "id": f"{channel_id};messageid=100",
                    "conversationType": "channel",
                },
                "channelData": {"channel": {"id": channel_id}},
            }
        )

    async def send_reply(text: str) -> None:
        await adapter._dispatch_activity(
            {
                "type": "message",
                "id": "200",
                "serviceUrl": "https://smba.example/amer/",
                "text": text,
                "from": {"aadObjectId": "aad-1", "name": "Alice"},
                "conversation": {
                    "id": f"{channel_id};messageid=100",
                    "conversationType": "channel",
                },
                "channelData": {"channel": {"id": channel_id}},
            }
        )

    async def send_self_mention(body: str) -> None:
        await adapter._dispatch_activity(
            {
                "type": "message",
                "id": "300",
                "serviceUrl": "https://smba.example/amer/",
                "text": f"<at>Switch Bot</at> {body}",
                "from": {"aadObjectId": "aad-1", "name": "Alice"},
                "recipient": {"id": "28:app-123"},
                "entities": [{"type": "mention", "mentioned": {"id": "28:app-123"}}],
                "conversation": {
                    "id": f"{channel_id};messageid=300",
                    "conversationType": "channel",
                },
                "channelData": {"channel": {"id": channel_id}},
            }
        )

    async def send_other_mention(body: str) -> None:
        await adapter._dispatch_activity(
            {
                "type": "message",
                "id": "301",
                "serviceUrl": "https://smba.example/amer/",
                "text": f"<at>Other</at> {body}",
                "from": {"aadObjectId": "aad-1", "name": "Alice"},
                "recipient": {"id": "28:app-123"},
                "entities": [{"type": "mention", "mentioned": {"id": "29:someone"}}],
                "conversation": {
                    "id": f"{channel_id};messageid=301",
                    "conversationType": "channel",
                },
                "channelData": {"channel": {"id": channel_id}},
            }
        )

    next_teams_id = 400

    async def send_command(text: str) -> None:
        nonlocal next_teams_id
        next_teams_id += 1
        await adapter._dispatch_activity(
            {
                "type": "message",
                "id": str(next_teams_id),
                "serviceUrl": "https://smba.example/amer/",
                "text": text,
                "from": {"aadObjectId": "aad-1", "name": "Alice"},
                "conversation": {"id": "a:1chat", "conversationType": "personal"},
            }
        )

    async def send_duplicate() -> None:
        activity = {
            "type": "message",
            "id": "500",
            "serviceUrl": "https://smba.example/amer/",
            "text": "once",
            "from": {"aadObjectId": "aad-1", "name": "Alice"},
            "conversation": {
                "id": f"{channel_id};messageid=500",
                "conversationType": "channel",
            },
            "channelData": {"channel": {"id": channel_id}},
        }
        await adapter._dispatch_activity(activity)
        await adapter._dispatch_activity(activity)

    return AdapterContractHarness(
        name="teams",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=channel_id,
        channel_type="channel_public",
        channel_name=None,
        sender_id="aad-1",
        sender_name="Alice",
        expected_self_mention_token="28:app-123",
        expected_top_level_ref="100",
        expected_reply_ref="200",
        expected_reply_root_id="100",
        expected_command_channel_id="a:1chat",
        expected_command_ref="401",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=None,
        send_duplicate=send_duplicate,
        expected_self_mention_content="@Switch Bot please help",
        expected_command_channel_type="direct",
    )


# ── Telegram harness ─────────────────────────────────────────────────────────


class _TelegramChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.type = "supergroup"
        self.title = "general"
        self.username = None
        self.is_forum = False


class _TelegramUser:
    def __init__(self, user_id: int, username: str) -> None:
        self.id = user_id
        self.username = username
        self.first_name = username.title()
        self.last_name = ""


class _TelegramInbound:
    def __init__(
        self,
        *,
        chat: _TelegramChat,
        message_id: int,
        text: str,
        from_user: _TelegramUser,
        reply_to_message: _TelegramInbound | None = None,
    ) -> None:
        self.chat = chat
        self.message_id = message_id
        self.text = text
        self.caption = None
        self.from_user = from_user
        self.reply_to_message = reply_to_message
        self.message_thread_id = None
        self.new_chat_members = None
        self.photo = None
        self.document = None


def _telegram_harness() -> AdapterContractHarness:
    chat_id = -1001234567890
    bot_user_id = 42
    bot_username = "acme_switch_bot"

    adapter = TelegramAdapter(
        config=TelegramConnectionConfig(
            bot_token="placeholder-telegram-token",
            bot_username=bot_username,
        )
    )
    adapter.set_feature_flags({})
    adapter._bot_user_id = bot_user_id
    every_sender_an_agent(adapter)

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    adapter._on_message = on_message
    adapter._on_command = on_command

    chat = _TelegramChat(chat_id)
    human = _TelegramUser(7, "alice")
    next_id = 100

    def alloc_id() -> int:
        nonlocal next_id
        current = next_id
        next_id += 1
        return current

    async def send_top_level(text: str) -> None:
        await adapter._handle_message(
            _TelegramInbound(chat=chat, message_id=11, text=text, from_user=human)
        )

    async def send_reply(text: str) -> None:
        parent = _TelegramInbound(chat=chat, message_id=5, text="root", from_user=human)
        await adapter._handle_message(
            _TelegramInbound(
                chat=chat,
                message_id=12,
                text=text,
                from_user=human,
                reply_to_message=parent,
            )
        )

    async def send_self_mention(body: str) -> None:
        await adapter._handle_message(
            _TelegramInbound(
                chat=chat,
                message_id=alloc_id(),
                text=f"hey @{bot_username} {body}",
                from_user=human,
            )
        )

    async def send_other_mention(body: str) -> None:
        await adapter._handle_message(
            _TelegramInbound(
                chat=chat,
                message_id=alloc_id(),
                text=f"hey @someone_else {body}",
                from_user=human,
            )
        )

    next_command_id = 300

    async def send_command(text: str) -> None:
        nonlocal next_command_id
        next_command_id += 1
        await adapter._handle_message(
            _TelegramInbound(
                chat=chat, message_id=next_command_id, text=text, from_user=human
            )
        )

    async def send_own_bot() -> None:
        await adapter._handle_message(
            _TelegramInbound(
                chat=chat,
                message_id=alloc_id(),
                text="echo",
                from_user=_TelegramUser(bot_user_id, bot_username),
            )
        )

    async def send_duplicate() -> None:
        msg = _TelegramInbound(chat=chat, message_id=99, text="once", from_user=human)
        await adapter._handle_message(msg)
        await adapter._handle_message(msg)

    return AdapterContractHarness(
        name="telegram",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=str(chat_id),
        channel_type="channel_private",
        channel_name="general",
        sender_id="7",
        sender_name="alice",
        expected_self_mention_token=bot_username,
        expected_top_level_ref=f"{chat_id}:11",
        expected_reply_ref=f"{chat_id}:12",
        expected_reply_root_id=f"{chat_id}:5",
        expected_command_channel_id=str(chat_id),
        expected_command_ref=f"{chat_id}:301",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
    )


# ── Google Chat harness ──────────────────────────────────────────────────────


_GCHAT_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_GCHAT_PEM_KEY = _GCHAT_RSA_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode("utf-8")

_GCHAT_SERVICE_ACCOUNT_JSON = json.dumps(
    {
        "type": "service_account",
        "project_id": "test-project-123",
        "private_key_id": "key-id-placeholder",
        "private_key": _GCHAT_PEM_KEY,
        "client_email": "switch-chat-bot@test-project-123.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
)


def _google_chat_harness() -> AdapterContractHarness:
    adapter = GoogleChatAdapter(
        GoogleChatConnectionConfig(
            service_account_json=_GCHAT_SERVICE_ACCOUNT_JSON,
            project_id="test-project-123",
            subscription_id="switch-chat-sub",
            topic_id="switch-chat-topic",
            slash_command_map={"1": "invite-agent"},
        )
    )
    adapter.client.get_space = AsyncMock(  # type: ignore[method-assign]
        return_value={"name": "spaces/SPACE1", "spaceType": "SPACE"}
    )

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    adapter.consumer.set_callbacks(on_message=on_message, on_command=on_command)
    next_id = 200

    def alloc_id() -> int:
        nonlocal next_id
        current = next_id
        next_id += 1
        return current

    async def send_top_level(text: str) -> None:
        assert (
            await adapter.consumer._handle_interaction_event(
                {
                    "type": "MESSAGE",
                    "space": {
                        "name": "spaces/SPACE1",
                        "type": "SPACE",
                        "displayName": "General",
                    },
                    "message": {
                        "name": "spaces/SPACE1/messages/MSG100",
                        "text": text,
                        "sender": {
                            "name": "users/USER123",
                            "displayName": "Alice",
                            "type": "HUMAN",
                        },
                        "thread": {"name": "spaces/SPACE1/threads/THREAD555"},
                    },
                },
                "evt-top",
            )
            is True
        )

    async def send_reply(text: str) -> None:
        assert (
            await adapter.consumer._handle_interaction_event(
                {
                    "type": "MESSAGE",
                    "space": {
                        "name": "spaces/SPACE1",
                        "type": "SPACE",
                        "displayName": "General",
                    },
                    "message": {
                        "name": "spaces/SPACE1/messages/THREAD999.REPLY9",
                        "text": text,
                        "threadReply": True,
                        "sender": {
                            "name": "users/USER123",
                            "displayName": "Alice",
                            "type": "HUMAN",
                        },
                        "thread": {"name": "spaces/SPACE1/threads/THREAD999"},
                    },
                },
                "evt-reply",
            )
            is True
        )

    async def send_self_mention(body: str) -> None:
        idx = alloc_id()
        assert (
            await adapter.consumer._handle_interaction_event(
                {
                    "type": "MESSAGE",
                    "space": {
                        "name": "spaces/SPACE1",
                        "type": "SPACE",
                        "displayName": "General",
                    },
                    "message": {
                        "name": f"spaces/SPACE1/messages/MSG{idx}",
                        "text": f"@SwitchBot {body}",
                        "argumentText": f" {body}",
                        "sender": {
                            "name": "users/USER123",
                            "displayName": "Alice",
                            "type": "HUMAN",
                        },
                        "thread": {"name": "spaces/SPACE1/threads/THREAD555"},
                        "annotations": [
                            {
                                "type": "USER_MENTION",
                                "userMention": {
                                    "user": {
                                        "name": "users/app",
                                        "displayName": "SwitchBot",
                                        "type": "BOT",
                                    }
                                },
                            }
                        ],
                    },
                },
                f"evt-{idx}",
            )
            is True
        )

    async def send_other_mention(body: str) -> None:
        idx = alloc_id()
        assert (
            await adapter.consumer._handle_interaction_event(
                {
                    "type": "MESSAGE",
                    "space": {
                        "name": "spaces/SPACE1",
                        "type": "SPACE",
                        "displayName": "General",
                    },
                    "message": {
                        "name": f"spaces/SPACE1/messages/MSG{idx}",
                        "text": f"@Other {body}",
                        "sender": {
                            "name": "users/USER123",
                            "displayName": "Alice",
                            "type": "HUMAN",
                        },
                        "thread": {"name": "spaces/SPACE1/threads/THREAD555"},
                    },
                },
                f"evt-{idx}",
            )
            is True
        )

    next_command_id = 300

    async def send_command(text: str) -> None:
        nonlocal next_command_id
        next_command_id += 1
        idx = next_command_id
        await adapter.consumer._handle_chat_message_event(
            {
                "type": "MESSAGE",
                "space": {"name": "spaces/SPACE1"},
                "message": {
                    "name": f"spaces/SPACE1/messages/MSG{idx}",
                    "text": text,
                    "sender": {
                        "name": "users/USER123",
                        "displayName": "Alice",
                        "type": "HUMAN",
                    },
                },
            },
            "spaces/SPACE1",
            "channel_public",
            "General",
            f"evt-{idx}",
        )

    async def send_own_bot() -> None:
        assert (
            await adapter.consumer._handle_interaction_event(
                {
                    "type": "MESSAGE",
                    "space": {"name": "spaces/SPACE1"},
                    "message": {
                        "name": "spaces/SPACE1/messages/MSG101",
                        "text": "echo from bot",
                        "sender": {"name": "users/app", "type": "BOT"},
                    },
                },
                "evt-bot",
            )
            is True
        )

    async def send_duplicate() -> None:
        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/SPACE1"},
            "message": {
                "name": "spaces/SPACE1/messages/SHARED_MSG_001",
                "text": "@SwitchBot hello world",
                "argumentText": " hello world",
                "sender": {
                    "name": "users/USER123",
                    "displayName": "Alice",
                    "type": "HUMAN",
                },
            },
        }
        assert (
            await adapter.consumer._handle_interaction_event(payload, "evt-dup-1")
            is True
        )
        assert (
            await adapter.consumer._handle_interaction_event(payload, "evt-dup-2")
            is True
        )

    return AdapterContractHarness(
        name="google_chat",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id="spaces/SPACE1",
        channel_type="channel_private",
        channel_name="General",
        sender_id="users/USER123",
        sender_name="Alice",
        expected_self_mention_token="bot",
        expected_top_level_ref="spaces/SPACE1/messages/MSG100",
        expected_reply_ref="spaces/SPACE1/messages/THREAD999.REPLY9",
        expected_reply_root_id="spaces/SPACE1/messages/THREAD999.THREAD999",
        expected_command_channel_id="spaces/SPACE1",
        expected_command_ref="spaces/SPACE1/messages/MSG301",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
        expected_self_mention_content="please help",
    )


_FACTORIES: dict[str, Callable[[], AdapterContractHarness]] = {
    "slack": _slack_harness,
    "discord": _discord_harness,
    "teams": _teams_harness,
    "telegram": _telegram_harness,
    "google_chat": _google_chat_harness,
}


@pytest.fixture(params=list(_FACTORIES))
def harness(request: pytest.FixtureRequest) -> AdapterContractHarness:
    return _FACTORIES[request.param]()


# ── Contract tests ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_inbound_message_bridged_with_channel_sender_and_content(
    harness: AdapterContractHarness,
) -> None:
    await harness.send_top_level("hello team")

    assert len(harness.messages) == 1
    msg = harness.messages[0]
    assert msg.channel_id == harness.channel_id
    assert msg.channel_type == harness.channel_type
    assert msg.channel_name == harness.channel_name
    assert msg.sender_id == harness.sender_id
    assert msg.sender_name == harness.sender_name
    assert msg.content == "hello team"
    assert msg.message_ref == harness.expected_top_level_ref
    assert msg.root_id is None
    assert msg.self_mention_token is None


@pytest.mark.asyncio
async def test_inbound_reply_sets_root_id_and_top_level_has_none(
    harness: AdapterContractHarness,
) -> None:
    await harness.send_top_level("top level")
    await harness.send_reply("a reply")

    assert len(harness.messages) == 2
    top, reply = harness.messages
    assert top.root_id is None
    assert top.message_ref == harness.expected_top_level_ref
    assert reply.channel_id == harness.channel_id
    assert reply.channel_name == harness.channel_name
    assert reply.root_id == harness.expected_reply_root_id
    assert reply.message_ref == harness.expected_reply_ref


@pytest.mark.asyncio
async def test_self_mention_token_set_when_bot_mentioned_and_none_otherwise(
    harness: AdapterContractHarness,
) -> None:
    await harness.send_self_mention("please help")
    await harness.send_other_mention("please help")

    assert len(harness.messages) == 2
    tagged, other = harness.messages
    assert tagged.self_mention_token == harness.expected_self_mention_token
    if harness.expected_self_mention_content is not None:
        assert tagged.content == harness.expected_self_mention_content
    assert other.self_mention_token is None


@pytest.mark.asyncio
async def test_bang_command_routes_to_on_command_and_non_command_stays_message(
    harness: AdapterContractHarness,
) -> None:
    await harness.send_command("!invite-agent @helper now")

    assert harness.messages == []
    assert len(harness.commands) == 1
    cmd = harness.commands[0]
    assert cmd.command == "invite-agent"
    assert cmd.args == "@helper now"
    assert cmd.channel_id == harness.expected_command_channel_id
    assert cmd.message_ref == harness.expected_command_ref
    if harness.expected_command_channel_type is not None:
        assert cmd.channel_type == harness.expected_command_channel_type
    if harness.expected_command_root_id is not None:
        assert cmd.root_id == harness.expected_command_root_id

    await harness.send_command("hello !not-a-command")
    assert len(harness.commands) == 1
    assert len(harness.messages) == 1
    assert harness.messages[0].content == "hello !not-a-command"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        name
        for name, factory in _FACTORIES.items()
        if factory().send_own_bot is not None
    ],
)
async def test_own_bot_message_is_dropped(name: str) -> None:
    h = _FACTORIES[name]()
    assert h.send_own_bot is not None
    await h.send_own_bot()
    assert h.messages == []
    assert h.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        name
        for name, factory in _FACTORIES.items()
        if factory().send_duplicate is not None
    ],
)
async def test_duplicate_message_id_is_deduplicated(name: str) -> None:
    h = _FACTORIES[name]()
    assert h.send_duplicate is not None
    await h.send_duplicate()
    assert len(h.messages) == 1


_PLAIN_TEXT = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd"),
        whitelist_characters=" .,!?",
    ),
    min_size=1,
    max_size=80,
).filter(lambda s: s.strip() != "")


@pytest.mark.parametrize("name", list(_FACTORIES))
@settings(max_examples=25, deadline=None)
@given(text=_PLAIN_TEXT)
def test_plain_text_survives_outbound_and_inbound_translation(
    name: str, text: str
) -> None:
    adapter = _FACTORIES[name]().adapter
    translated = adapter.translate_outbound(text)
    roundtripped = adapter.translate_inbound(translated)
    assert roundtripped.strip() == text.strip()

"""Shared behavioral contract suite for collaboration `PlatformAdapter`s.

Every `PlatformAdapter` translates platform-native inbound events into the same
normalized `InboundMessage` / `InboundCommand` contract and preserves plain text
across `translate_outbound` / `translate_inbound`. Testing those shared
invariants once — parameterized across adapters — keeps per-adapter test files
focused on platform-specific quirks instead of repeating identical assertions.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import discord
import httpx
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
from switch_core.bridges.collaboration.install import WebhookRequest
from switch_core.bridges.collaboration.lark.adapter import (
    LarkAdapter,
    LarkConnectionConfig,
)
from switch_core.bridges.collaboration.matrix.adapter import (
    MatrixAdapter,
    MatrixConnectionConfig,
)
from switch_core.bridges.collaboration.models import InboundCommand, InboundMessage
from switch_core.bridges.collaboration.rocketchat.adapter import (
    RocketChatAdapter,
    RocketChatConnectionConfig,
)
from switch_core.bridges.collaboration.rocketchat.realtime import MY_MESSAGES
from switch_core.bridges.collaboration.signal.adapter import (
    SignalAdapter,
    SignalConnectionConfig,
)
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
from switch_core.bridges.collaboration.webex.adapter import (
    WebexAdapter,
    WebexConnectionConfig,
)
from switch_core.bridges.collaboration.webex.client import WebexId
from switch_core.bridges.collaboration.whatsapp.adapter import (
    SIGNATURE_HEADER as WA_SIGNATURE_HEADER,
)
from switch_core.bridges.collaboration.whatsapp.adapter import (
    WhatsAppAdapter,
    WhatsAppConnectionConfig,
)
from switch_core.bridges.collaboration.whatsapp.adapter import (
    sign as wa_sign,
)
from switch_core.bridges.collaboration.zulip import adapter as zulip_module
from switch_core.bridges.collaboration.zulip.adapter import (
    ZulipAdapter,
    ZulipConnectionConfig,
)
from switch_core.outbound import OutboundPolicy

from .agent_senders import every_sender_an_agent
from .matrix_fakes import (
    ALICE as MATRIX_ALICE,
)
from .matrix_fakes import (
    BOT as MATRIX_BOT,
)
from .matrix_fakes import (
    ROOM as MATRIX_ROOM,
)
from .matrix_fakes import (
    FakeHomeserver,
    Recorder,
    batch,
    make_adapter,
    message_event,
)
from .matrix_fakes import (
    start as start_matrix_adapter,
)
from .rocketchat_fakes import (
    BOT_ID as RC_BOT_ID,
)
from .rocketchat_fakes import (
    BOT_USERNAME as RC_BOT_USERNAME,
)
from .rocketchat_fakes import (
    ROOM as RC_ROOM,
)
from .rocketchat_fakes import (
    FakeRocketChat,
    started_adapter,
)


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
    expected_self_mention_token: str | None
    expected_top_level_ref: str
    expected_reply_ref: str
    expected_reply_root_id: str
    expected_command_channel_id: str
    expected_command_ref: str

    # Actions that feed real platform-native events into the adapter.
    send_top_level: Callable[[str], Awaitable[None]]
    send_reply: Callable[[str], Awaitable[None]]
    send_self_mention: Callable[[str], Awaitable[None]] | None
    send_other_mention: Callable[[str], Awaitable[None]] | None
    send_command: Callable[[str], Awaitable[None]]
    send_own_bot: Callable[[], Awaitable[None]] | None
    send_duplicate: Callable[[], Awaitable[None]] | None

    # Optional expected content override when a platform transforms mention markup
    # (e.g. Teams `<at>Switch Bot</at>` -> `@Switch Bot`, Google Chat `argumentText`).
    expected_self_mention_content: str | None = None
    expected_command_channel_type: str | None = None
    expected_command_root_id: str | None = None
    cleanup: Callable[[], Awaitable[None]] | None = None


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


# ── Matrix harness ───────────────────────────────────────────────────────────


async def _matrix_harness(monkeypatch: pytest.MonkeyPatch) -> AdapterContractHarness:
    homeserver = FakeHomeserver()
    homeserver.state[(MATRIX_ROOM, "m.room.name", "")] = {"name": "Ops"}
    homeserver.account_data["com.switch.matrix.sync.bridge-1"] = {"next_batch": "s1"}
    adapter = make_adapter(monkeypatch, homeserver)
    recorder = Recorder()
    await start_matrix_adapter(adapter, recorder)
    # Wait for the initial empty sync so subsequent batches are numbered cleanly.
    sync_count = 1
    await homeserver.until_syncs(sync_count)
    next_batch = 2

    async def deliver(events: list[dict[str, Any]]) -> None:
        nonlocal sync_count, next_batch
        homeserver.queue(batch(f"s{next_batch}", events))
        next_batch += 1
        sync_count += 1
        await homeserver.until_syncs(sync_count)

    async def send_top_level(text: str) -> None:
        await deliver([message_event("$m1", text)])

    async def send_reply(text: str) -> None:
        await deliver(
            [
                message_event(
                    "$r1",
                    text,
                    **{
                        "m.relates_to": {
                            "rel_type": "m.thread",
                            "event_id": "$root",
                            "is_falling_back": True,
                            "m.in_reply_to": {"event_id": "$latest"},
                        }
                    },
                )
            ]
        )

    async def send_self_mention(body: str) -> None:
        await deliver(
            [
                message_event(
                    "$sm1",
                    f"Switch Bot: {body}",
                    **{"m.mentions": {"user_ids": [MATRIX_BOT]}},
                )
            ]
        )

    async def send_other_mention(body: str) -> None:
        await deliver([message_event("$om1", f"@other {body}")])

    next_cmd = 0

    async def send_command(text: str) -> None:
        nonlocal next_cmd
        next_cmd += 1
        thread = {"m.relates_to": {"rel_type": "m.thread", "event_id": "$root"}}
        await deliver([message_event(f"$c{next_cmd}", text, **thread)])

    async def send_own_bot() -> None:
        await deliver([message_event("$mine", "an agent's reply", sender=MATRIX_BOT)])

    async def send_duplicate() -> None:
        event = message_event("$twice", "hello")
        await deliver([event, event])

    return AdapterContractHarness(
        name="matrix",
        adapter=adapter,
        messages=recorder.messages,
        commands=recorder.commands,
        channel_id=MATRIX_ROOM,
        channel_type="channel_private",
        channel_name="Ops",
        sender_id=MATRIX_ALICE,
        sender_name="alice",
        expected_self_mention_token="switch-bot",
        expected_top_level_ref="$m1",
        expected_reply_ref="$r1",
        expected_reply_root_id="$root",
        expected_command_channel_id=MATRIX_ROOM,
        expected_command_ref="$c1",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
        expected_command_root_id="$root",
        cleanup=adapter.stop,
    )


# ── Rocket.Chat harness ──────────────────────────────────────────────────────


async def _rocketchat_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> AdapterContractHarness:
    fake = FakeRocketChat()
    adapter = await started_adapter(fake, monkeypatch)
    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    adapter._on_message = on_message
    adapter._on_command = on_command

    ada = {"_id": "ada-id", "username": "ada", "name": "Ada Person"}
    in_room = {"roomParticipant": True, "roomType": "c", "roomName": "general"}

    def make_msg(**fields: Any) -> dict[str, Any]:
        return {
            "_id": "msg-1",
            "rid": RC_ROOM,
            "msg": "hello",
            "ts": {"$date": 1793472333154},
            "u": ada,
            "_updatedAt": {"$date": 1793472333176},
            "mentions": [],
            **fields,
        }

    async def deliver(message: dict[str, Any]) -> None:
        await adapter._on_realtime_event(
            "stream-room-messages", MY_MESSAGES, [message, in_room]
        )

    async def send_top_level(text: str) -> None:
        await deliver(make_msg(_id="msg-1", msg=text))

    async def send_reply(text: str) -> None:
        await deliver(make_msg(_id="reply-1", msg=text, tmid="root"))

    async def send_self_mention(body: str) -> None:
        await deliver(
            make_msg(
                _id="sm-1",
                msg=f"hi @{RC_BOT_USERNAME} {body}",
                mentions=[{"_id": RC_BOT_ID}],
            )
        )

    async def send_other_mention(body: str) -> None:
        await deliver(make_msg(_id="om-1", msg=f"hi @other {body}"))

    next_cmd = 0

    async def send_command(text: str) -> None:
        nonlocal next_cmd
        next_cmd += 1
        await deliver(make_msg(_id=f"cmd-{next_cmd}", msg=text, tmid="root"))

    async def send_own_bot() -> None:
        bot = {"_id": RC_BOT_ID, "username": RC_BOT_USERNAME}
        await deliver(make_msg(_id="bot-1", u=bot, alias="coder"))

    async def send_duplicate() -> None:
        await deliver(make_msg(_id="dup-1", msg="once"))
        await deliver(make_msg(_id="dup-1", msg="once"))

    return AdapterContractHarness(
        name="rocketchat",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=RC_ROOM,
        channel_type="channel_public",
        channel_name="general",
        sender_id="ada-id",
        sender_name="ada",
        expected_self_mention_token=RC_BOT_USERNAME,
        expected_top_level_ref="msg-1",
        expected_reply_ref="reply-1",
        expected_reply_root_id="root",
        expected_command_channel_id=RC_ROOM,
        expected_command_ref="cmd-1",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
        expected_command_root_id="root",
        cleanup=adapter.stop,
    )


# ── Zulip harness ────────────────────────────────────────────────────────────


async def _zulip_harness(monkeypatch: pytest.MonkeyPatch) -> AdapterContractHarness:
    bot_id = 10
    person_id = 9
    stream_id = 6
    posted: list[httpx.Request] = []
    topic_root = 15

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/messages":
            posted.append(request)
            return httpx.Response(200, json={"result": "success", "msg": "", "id": 99})
        if request.method == "GET" and request.url.path == "/api/v1/users/me":
            return httpx.Response(
                200,
                json={
                    "result": "success",
                    "msg": "",
                    "user_id": bot_id,
                    "full_name": "Switch",
                    "is_bot": True,
                },
            )
        if (
            request.method == "GET"
            and request.url.path == f"/api/v1/streams/{stream_id}"
        ):
            return httpx.Response(
                200,
                json={
                    "result": "success",
                    "msg": "",
                    "stream": {
                        "stream_id": stream_id,
                        "name": "ops",
                        "invite_only": False,
                    },
                },
            )
        if request.method == "GET" and request.url.path == f"/api/v1/users/{person_id}":
            return httpx.Response(
                200,
                json={
                    "result": "success",
                    "msg": "",
                    "user": {"user_id": person_id, "is_bot": False},
                },
            )
        if request.method == "GET" and request.url.path == "/api/v1/messages":
            return httpx.Response(
                200,
                json={
                    "result": "success",
                    "msg": "",
                    "messages": [{"id": topic_root, "subject": "deploys"}],
                },
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    def make_client(
        config: ZulipConnectionConfig, policy: OutboundPolicy
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=config.server_url,
            auth=(config.bot_email, config.api_key),
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(zulip_module, "_client", make_client)

    adapter = ZulipAdapter(
        config=ZulipConnectionConfig.model_validate(
            {
                "server_url": "https://chat.example.com",
                "bot_email": "switch-bot@chat.example.com",
                "api_key": "placeholder-zulip-key",
            }
        )
    )
    every_sender_an_agent(adapter)
    adapter.set_listening(False)
    adapter.set_outbound_policy(OutboundPolicy.parse(""))

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    async def ignore(_: Any) -> None:
        return None

    await adapter.start(on_message, on_command, ignore, ignore, ignore)

    def make_msg(**fields: Any) -> dict[str, Any]:
        return {
            "id": 15,
            "type": "stream",
            "stream_id": stream_id,
            "display_recipient": "ops",
            "subject": "deploys",
            "sender_id": person_id,
            "sender_full_name": "Test Person",
            "sender_email": "user9@chat.example.com",
            "content": "hello",
            **fields,
        }

    async def send_top_level(text: str) -> None:
        nonlocal topic_root
        topic_root = 15
        await adapter._relay(make_msg(id=15, content=text), [])

    async def send_reply(text: str) -> None:
        nonlocal topic_root
        topic_root = 12
        await adapter._relay(make_msg(id=16, subject="incident", content=text), [])

    async def send_self_mention(body: str) -> None:
        nonlocal topic_root
        topic_root = 20
        await adapter._relay(
            make_msg(id=20, subject="mention", content=f"@**Switch** {body}"),
            ["mentioned"],
        )

    async def send_other_mention(body: str) -> None:
        nonlocal topic_root
        topic_root = 21
        await adapter._relay(
            make_msg(id=21, subject="other", content=f"@**helper** {body}"), []
        )

    next_cmd = 30

    async def send_command(text: str) -> None:
        nonlocal topic_root, next_cmd
        topic_root = 12
        next_cmd += 1
        await adapter._relay(
            make_msg(id=next_cmd, subject="cmd-topic", content=text), []
        )

    async def send_own_bot() -> None:
        await adapter._relay(make_msg(sender_id=bot_id), [])
        await adapter._relay(make_msg(type="private", sender_id=bot_id), [])
        assert posted == []

    return AdapterContractHarness(
        name="zulip",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=str(stream_id),
        channel_type="channel_public",
        channel_name="ops",
        sender_id=str(person_id),
        sender_name="Test Person",
        expected_self_mention_token="Switch",
        expected_top_level_ref="15",
        expected_reply_ref="16",
        expected_reply_root_id="12",
        expected_command_channel_id=str(stream_id),
        expected_command_ref="31",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=None,
        expected_command_root_id="12",
        cleanup=adapter.stop,
    )


# ── Signal harness ───────────────────────────────────────────────────────────


async def _signal_harness(monkeypatch: pytest.MonkeyPatch) -> AdapterContractHarness:
    account = "+15550000001"
    alice = "+919812345678"
    alice_uuid = "0f6c2a1e-3b4d-4e5f-8a9b-0c1d2e3f4a5b"

    adapter = SignalAdapter(
        config=SignalConnectionConfig.model_validate(
            {
                "daemon_url": "http://localhost:8080",
                "account": account,
                "allowed_senders": f"{alice}, {account}",
                "default_agent": "claude",
            }
        )
    )
    every_sender_an_agent(adapter)
    adapter.set_outbound_policy(OutboundPolicy.parse(""))
    adapter.set_listening(False)

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    async def ignore(_: Any) -> None:
        return None

    await adapter.start(on_message, on_command, ignore, ignore, ignore)

    def received(text: str, *, ts: int, **data: Any) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "method": "receive",
            "params": {
                "account": account,
                "envelope": {
                    "source": alice,
                    "sourceNumber": alice,
                    "sourceUuid": alice_uuid,
                    "sourceName": "Alice",
                    "timestamp": ts,
                    "dataMessage": {"timestamp": ts, "message": text, **data},
                },
            },
        }

    async def send_top_level(text: str) -> None:
        await adapter.handle_event(received(text, ts=1_699_999_999_000))

    async def send_reply(text: str) -> None:
        quote = {"id": 1_699_000_000_000, "authorNumber": account, "text": "earlier"}
        await adapter.handle_event(received(text, ts=1_699_999_999_100, quote=quote))

    next_cmd_ts = 1_699_999_999_200

    async def send_command(text: str) -> None:
        nonlocal next_cmd_ts
        next_cmd_ts += 1
        await adapter.handle_event(received(text, ts=next_cmd_ts))

    return AdapterContractHarness(
        name="signal",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=alice,
        channel_type="direct",
        channel_name=None,
        sender_id=alice,
        sender_name="Alice",
        expected_self_mention_token=None,
        expected_top_level_ref=f"1699999999000:{alice}",
        expected_reply_ref=f"1699999999100:{alice}",
        expected_reply_root_id=f"1699000000000:{account}",
        expected_command_channel_id=alice,
        expected_command_ref=f"1699999999201:{alice}",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=None,
        send_other_mention=None,
        send_command=send_command,
        send_own_bot=None,
        send_duplicate=None,
        cleanup=adapter.stop,
    )


# ── Webex harness ────────────────────────────────────────────────────────────


async def _webex_harness(monkeypatch: pytest.MonkeyPatch) -> AdapterContractHarness:
    bot_uuid = "b0b0b0b0-0000-4000-8000-000000000001"
    ada_uuid = "ada0ada0-0000-4000-8000-000000000002"
    room_uuid = "f00df00d-0000-4000-8000-000000000003"
    bot_id = WebexId("us", "PEOPLE", bot_uuid).encode()
    ada_id = WebexId("us", "PEOPLE", ada_uuid).encode()
    room_id = WebexId("us", "ROOM", room_uuid).encode()

    store: dict[str, dict[str, Any]] = {}
    sent_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        sent_paths.append(path)
        if path == "/people/me":
            return httpx.Response(
                200,
                json={
                    "id": bot_id,
                    "type": "bot",
                    "displayName": "Switch",
                    "emails": ["switch@webex.bot"],
                },
            )
        if path == f"/rooms/{room_id}":
            return httpx.Response(
                200, json={"id": room_id, "title": "Payments", "type": "group"}
            )
        if path.startswith("/messages/") and request.method == "GET":
            msg = store.get(path.split("/", 2)[2])
            return (
                httpx.Response(200, json=msg)
                if msg is not None
                else httpx.Response(404, json={"message": "not found"})
            )
        return httpx.Response(404, json={"message": f"unexpected {path}"})

    adapter = WebexAdapter(
        config=WebexConnectionConfig(bot_token="placeholder-webex-token"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    every_sender_an_agent(adapter)
    adapter.set_listening(False)

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    async def ignore(_: Any) -> None:
        return None

    await adapter.start(on_message, on_command, ignore, ignore, ignore)

    def add_message(uuid: str, **fields: Any) -> str:
        msg_id = WebexId("us", "MESSAGE", uuid).encode()
        store[msg_id] = {
            "id": msg_id,
            "roomId": room_id,
            "roomType": "group",
            "personId": ada_id,
            "personEmail": "ada@example.com",
            "created": "2026-12-01T00:00:00Z",
            **fields,
        }
        return msg_id

    def post(uuid: str, *, actor_uuid: str = ada_uuid) -> dict[str, Any]:
        return {
            "id": uuid,
            "verb": "post",
            "actor": {"id": actor_uuid},
            "target": {"id": room_uuid},
        }

    top_uuid = "aaaa0000-0000-4000-8000-000000000001"
    reply_uuid = "aaaa0000-0000-4000-8000-000000000002"
    root_msg_id = WebexId("us", "MESSAGE", top_uuid).encode()
    reply_msg_id = WebexId("us", "MESSAGE", reply_uuid).encode()
    cmd_uuid_1 = "aaaa0000-0000-4000-8000-000000000021"
    cmd_msg_id_1 = WebexId("us", "MESSAGE", cmd_uuid_1).encode()

    async def send_top_level(text: str) -> None:
        add_message(top_uuid, text=text)
        await adapter._on_activity(post(top_uuid))

    async def send_reply(text: str) -> None:
        add_message(reply_uuid, text=text, parentId=root_msg_id)
        await adapter._on_activity(post(reply_uuid))

    async def send_self_mention(body: str) -> None:
        uuid = "aaaa0000-0000-4000-8000-000000000010"
        add_message(
            uuid,
            html=f'<p><spark-mention data-object-type="person" data-object-id="{bot_id}">Switch</spark-mention> {body}</p>',
            text=f"Switch {body}",
        )
        await adapter._on_activity(post(uuid))

    async def send_other_mention(body: str) -> None:
        uuid = "aaaa0000-0000-4000-8000-000000000011"
        add_message(
            uuid,
            html=f'<p><spark-mention data-object-type="person" data-object-id="{bot_id}">Switch</spark-mention> @coder {body}</p>',
        )
        await adapter._on_activity(post(uuid))

    cmd_index = 20

    async def send_command(text: str) -> None:
        nonlocal cmd_index
        cmd_index += 1
        uuid = f"aaaa0000-0000-4000-8000-{cmd_index:012d}"
        add_message(uuid, text=text)
        await adapter._on_activity(post(uuid))

    async def send_own_bot() -> None:
        sent_paths.clear()
        await adapter._on_activity(
            post("aaaa0000-0000-4000-8000-000000000013", actor_uuid=bot_uuid)
        )
        assert not any(p.startswith("/messages/") for p in sent_paths)

    async def send_duplicate() -> None:
        uuid = "aaaa0000-0000-4000-8000-000000000014"
        add_message(uuid, text="once")
        await adapter._on_activity(post(uuid))
        await adapter._on_activity(post(uuid))

    return AdapterContractHarness(
        name="webex",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=room_id,
        channel_type="channel_private",
        channel_name="Payments",
        sender_id=ada_id,
        sender_name="ada",
        expected_self_mention_token="switch",
        expected_top_level_ref=root_msg_id,
        expected_reply_ref=reply_msg_id,
        expected_reply_root_id=root_msg_id,
        expected_command_channel_id=room_id,
        expected_command_ref=cmd_msg_id_1,
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
        expected_self_mention_content="please help",
        cleanup=adapter.stop,
    )


# ── Lark harness ─────────────────────────────────────────────────────────────


async def _lark_harness(monkeypatch: pytest.MonkeyPatch) -> AdapterContractHarness:
    bot_id = "ou_bot"
    ada_id = "ou_ada"
    chat_id = "oc_payments"
    sent_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sent_paths.append(path)
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200}
            )
        if path == "/open-apis/bot/v3/info":
            return httpx.Response(
                200, json={"code": 0, "bot": {"open_id": bot_id, "app_name": "Switch"}}
            )
        if path == f"/open-apis/contact/v3/users/{ada_id}":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"user": {"name": "Ada", "email": "ada@example.com"}},
                },
            )
        if path == f"/open-apis/im/v1/chats/{chat_id}":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "name": "Payments",
                        "chat_mode": "group",
                        "chat_type": "private",
                    },
                },
            )
        return httpx.Response(404, json={"code": 404, "msg": f"unexpected {path}"})

    adapter = LarkAdapter(
        config=LarkConnectionConfig(app_id="cli_test", app_secret="placeholder"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    every_sender_an_agent(adapter)
    adapter.set_listening(False)

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    async def ignore(_: Any) -> None:
        return None

    await adapter.start(on_message, on_command, ignore, ignore, ignore)

    def receive(
        message_id: str,
        text: str,
        *,
        sender: str = ada_id,
        sender_type: str = "user",
        root_id: str | None = None,
        mentions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        message: dict[str, Any] = {
            "message_id": message_id,
            "chat_id": chat_id,
            "chat_type": "group",
            "message_type": "text",
            "content": json.dumps({"text": text}),
            "mentions": mentions or [],
        }
        if root_id:
            message["root_id"] = root_id
        return {
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "sender": {
                    "sender_id": {"open_id": sender},
                    "sender_type": sender_type,
                },
                "message": message,
            },
        }

    bot_mention = [{"key": "@_user_1", "id": {"open_id": bot_id}, "name": "Switch"}]
    cmd_index = 0

    async def send_top_level(text: str) -> None:
        await adapter._on_event(receive("om_top", text))

    async def send_reply(text: str) -> None:
        await adapter._on_event(receive("om_reply", text, root_id="om_top"))

    async def send_self_mention(body: str) -> None:
        await adapter._on_event(
            receive("om_self", f"@_user_1 {body}", mentions=bot_mention)
        )

    async def send_other_mention(body: str) -> None:
        await adapter._on_event(
            receive("om_other", f"@_user_1 @coder {body}", mentions=bot_mention)
        )

    async def send_command(text: str) -> None:
        nonlocal cmd_index
        cmd_index += 1
        await adapter._on_event(receive(f"om_cmd_{cmd_index}", text))

    async def send_own_bot() -> None:
        sent_paths.clear()
        await adapter._on_event(
            receive("om_own", "hello", sender=bot_id, sender_type="app")
        )
        assert not any("/contact/" in p for p in sent_paths)

    async def send_duplicate() -> None:
        await adapter._on_event(receive("om_dup", "once"))
        await adapter._on_event(receive("om_dup", "once"))

    return AdapterContractHarness(
        name="lark",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=chat_id,
        channel_type="channel_private",
        channel_name="Payments",
        sender_id=ada_id,
        sender_name="ada",
        expected_self_mention_token="Switch",
        expected_top_level_ref="om_top",
        expected_reply_ref="om_reply",
        expected_reply_root_id="om_top",
        expected_command_channel_id=chat_id,
        expected_command_ref="om_cmd_1",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=send_self_mention,
        send_other_mention=send_other_mention,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=send_duplicate,
        expected_self_mention_content="please help",
        cleanup=adapter.stop,
    )


# ── WhatsApp harness ─────────────────────────────────────────────────────────


async def _whatsapp_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> AdapterContractHarness:
    business_number = "15550783881"
    phone_number_id = "106540352242922"
    person = "16505551234"
    person_id = "US.13491208655302741918"
    app_secret = "placeholder-wa-secret"
    receipts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/messages"):
            body = json.loads(request.content)
            if body.get("status") == "read":
                receipts.append(body)
                return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"success": True})

    real_client = httpx.AsyncClient

    def make_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)

    adapter = WhatsAppAdapter(
        config=WhatsAppConnectionConfig.model_validate(
            {
                "access_token": "placeholder-wa-token",
                "app_id": "1234567890123456",
                "phone_number_id": phone_number_id,
                "app_secret": app_secret,
                "verify_token": "placeholder-verify-token",
            }
        )
    )
    every_sender_an_agent(adapter)
    adapter.set_webhook_url("https://switch.example/messaging/bridges/b-1/events")

    messages: list[InboundMessage] = []
    commands: list[InboundCommand] = []

    async def on_message(msg: InboundMessage) -> None:
        messages.append(msg)

    async def on_command(cmd: InboundCommand) -> None:
        commands.append(cmd)

    async def ignore(_: Any) -> None:
        return None

    await adapter.start(on_message, on_command, ignore, ignore, ignore)

    async def deliver(
        wamid: str, body_text: str, *, sender: str = person, **extra: Any
    ) -> None:
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "102290129340398",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {
                                    "display_phone_number": business_number,
                                    "phone_number_id": phone_number_id,
                                },
                                "contacts": [
                                    {
                                        "profile": {"name": "Ada Lovelace"},
                                        "wa_id": sender,
                                        "user_id": person_id,
                                    }
                                ],
                                "messages": [
                                    {
                                        "from": sender,
                                        "from_user_id": person_id,
                                        "timestamp": "1761700000",
                                        "id": wamid,
                                        "type": "text",
                                        "text": {"body": body_text},
                                        **extra,
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        raw = json.dumps(payload).encode()
        req = WebhookRequest(
            method="POST",
            headers={WA_SIGNATURE_HEADER: wa_sign(app_secret, raw)},
            query={},
            body=raw,
        )
        await adapter.verify_webhook(req)
        event = adapter.parse_webhook(req)
        await adapter.dispatch_event(
            envelope_type=event.envelope_type, payload=event.payload
        )

    async def send_top_level(text: str) -> None:
        await deliver("wamid.in1", text)

    async def send_reply(text: str) -> None:
        await deliver(
            "wamid.in2", text, context={"from": business_number, "id": "wamid.out7"}
        )

    next_cmd = 7

    async def send_command(text: str) -> None:
        nonlocal next_cmd
        next_cmd += 1
        await deliver(f"wamid.in{next_cmd}", text)
        assert receipts == []

    async def send_own_bot() -> None:
        await deliver("wamid.echo", "our own words", sender=business_number)

    return AdapterContractHarness(
        name="whatsapp",
        adapter=adapter,
        messages=messages,
        commands=commands,
        channel_id=person_id,
        channel_type="lobby",
        channel_name="Ada Lovelace",
        sender_id=person_id,
        sender_name=f"AdaLovelace_{person_id}",
        expected_self_mention_token=None,
        expected_top_level_ref="wamid.in1",
        expected_reply_ref="wamid.in2",
        expected_reply_root_id="wamid.out7",
        expected_command_channel_id=person_id,
        expected_command_ref="wamid.in8",
        send_top_level=send_top_level,
        send_reply=send_reply,
        send_self_mention=None,
        send_other_mention=None,
        send_command=send_command,
        send_own_bot=send_own_bot,
        send_duplicate=None,
        expected_command_channel_type="lobby",
        cleanup=adapter.stop,
    )


_SYNC_FACTORIES: dict[str, Callable[[], AdapterContractHarness]] = {
    "slack": _slack_harness,
    "discord": _discord_harness,
    "teams": _teams_harness,
    "telegram": _telegram_harness,
    "google_chat": _google_chat_harness,
}

_ASYNC_FACTORIES: dict[
    str, Callable[[pytest.MonkeyPatch], Awaitable[AdapterContractHarness]]
] = {
    "matrix": _matrix_harness,
    "rocketchat": _rocketchat_harness,
    "zulip": _zulip_harness,
    "signal": _signal_harness,
    "webex": _webex_harness,
    "lark": _lark_harness,
    "whatsapp": _whatsapp_harness,
}

_ALL_ADAPTERS: list[str] = [*_SYNC_FACTORIES, *_ASYNC_FACTORIES]
_SELF_MENTION_ADAPTERS: list[str] = [
    n for n in _ALL_ADAPTERS if n not in {"signal", "whatsapp"}
]
_OWN_BOT_ADAPTERS: list[str] = [
    n for n in _ALL_ADAPTERS if n not in {"teams", "signal"}
]
_DEDUPE_ADAPTERS: list[str] = [
    n for n in _ALL_ADAPTERS if n not in {"zulip", "signal", "whatsapp"}
]


async def _build_harness(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> AdapterContractHarness:
    if name in _SYNC_FACTORIES:
        return _SYNC_FACTORIES[name]()
    return await _ASYNC_FACTORIES[name](monkeypatch)


@pytest.fixture(params=_ALL_ADAPTERS)
async def harness(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AdapterContractHarness]:
    h = await _build_harness(request.param, monkeypatch)
    try:
        yield h
    finally:
        if h.cleanup is not None:
            await h.cleanup()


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
    assert msg.sender_is_app is False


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
@pytest.mark.parametrize("name", _SELF_MENTION_ADAPTERS)
async def test_self_mention_token_set_when_bot_mentioned_and_none_otherwise(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await _build_harness(name, monkeypatch)
    try:
        assert h.send_self_mention is not None
        assert h.send_other_mention is not None
        await h.send_self_mention("please help")
        await h.send_other_mention("please help")

        assert len(h.messages) == 2
        tagged, other = h.messages
        assert tagged.self_mention_token == h.expected_self_mention_token
        if h.expected_self_mention_content is not None:
            assert tagged.content == h.expected_self_mention_content
        assert other.self_mention_token is None
    finally:
        if h.cleanup is not None:
            await h.cleanup()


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
    assert cmd.sender_name == harness.sender_name
    if harness.expected_command_channel_type is not None:
        assert cmd.channel_type == harness.expected_command_channel_type
    if harness.expected_command_root_id is not None:
        assert cmd.root_id == harness.expected_command_root_id

    await harness.send_command("hello !not-a-command")
    assert len(harness.commands) == 1
    assert len(harness.messages) == 1
    assert harness.messages[0].content == "hello !not-a-command"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _OWN_BOT_ADAPTERS)
async def test_own_bot_message_is_dropped(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await _build_harness(name, monkeypatch)
    try:
        assert h.send_own_bot is not None
        await h.send_own_bot()
        assert h.messages == []
        assert h.commands == []
    finally:
        if h.cleanup is not None:
            await h.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _DEDUPE_ADAPTERS)
async def test_duplicate_message_id_is_deduplicated(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await _build_harness(name, monkeypatch)
    try:
        assert h.send_duplicate is not None
        await h.send_duplicate()
        assert len(h.messages) == 1
    finally:
        if h.cleanup is not None:
            await h.cleanup()


def _translation_adapter(name: str) -> PlatformAdapter:
    if name in _SYNC_FACTORIES:
        return _SYNC_FACTORIES[name]().adapter
    if name == "matrix":
        return MatrixAdapter(
            config=MatrixConnectionConfig(
                homeserver_url="https://matrix.example.org",
                bot_user_id=MATRIX_BOT,
                access_token="placeholder-matrix-token",
            )
        )
    if name == "rocketchat":
        return RocketChatAdapter(
            config=RocketChatConnectionConfig(
                server_url="https://chat.example.org",
                bot_user_id=RC_BOT_ID,
                personal_access_token="placeholder-rc-token",
            )
        )
    if name == "zulip":
        return ZulipAdapter(
            config=ZulipConnectionConfig.model_validate(
                {
                    "server_url": "https://chat.example.com",
                    "bot_email": "switch-bot@chat.example.com",
                    "api_key": "placeholder-zulip-key",
                }
            )
        )
    if name == "signal":
        return SignalAdapter(
            config=SignalConnectionConfig.model_validate(
                {
                    "daemon_url": "http://localhost:8080",
                    "account": "+15550000001",
                    "allowed_senders": "+919812345678",
                }
            )
        )
    if name == "webex":
        return WebexAdapter(
            config=WebexConnectionConfig(bot_token="placeholder-webex-token")
        )
    if name == "lark":
        return LarkAdapter(
            config=LarkConnectionConfig(app_id="cli_test", app_secret="placeholder")
        )
    if name == "whatsapp":
        return WhatsAppAdapter(
            config=WhatsAppConnectionConfig.model_validate(
                {
                    "access_token": "placeholder-wa-token",
                    "app_id": "1234567890123456",
                    "phone_number_id": "106540352242922",
                    "app_secret": "placeholder-wa-secret",
                    "verify_token": "placeholder-verify-token",
                }
            )
        )
    raise AssertionError(f"unknown adapter {name}")


_PLAIN_TEXT = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd"),
        whitelist_characters=" .,!?",
    ),
    min_size=1,
    max_size=80,
).filter(lambda s: s.strip() != "")


@pytest.mark.parametrize("name", _ALL_ADAPTERS)
@settings(max_examples=25, deadline=None)
@given(text=_PLAIN_TEXT)
def test_plain_text_survives_outbound_and_inbound_translation(
    name: str, text: str
) -> None:
    adapter = _translation_adapter(name)
    translated = adapter.translate_outbound(text)
    roundtripped = adapter.translate_inbound(translated)
    assert roundtripped.strip() == text.strip()

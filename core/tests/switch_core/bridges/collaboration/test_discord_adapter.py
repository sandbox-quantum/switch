from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import patch

import discord
import httpx
import pytest
from discord.http import handle_message_parameters

from switch_core.bridges.agent.commands import HELP_HEADING, commands_for
from switch_core.bridges.collaboration.adapter import MessagePartlySent
from switch_core.bridges.collaboration.discord import adapter as adapter_module
from switch_core.bridges.collaboration.discord import connection as connection_module
from switch_core.bridges.collaboration.discord.adapter import (
    _WEBHOOK_NAME,
    DiscordAdapter,
    DiscordConnectionConfig,
)
from switch_core.bridges.collaboration.discord.slash import VIEW_ACTIVITY_COMMAND
from switch_core.bridges.collaboration.inbound_files import FileTooLarge
from switch_core.bridges.collaboration.models import (
    InboundCommand,
    InboundMessage,
    PendingFile,
)

from .agent_senders import every_sender_an_agent

GUILD_ID = 900
CHANNEL_ID = 100
BOT_USER_ID = 42
BRIDGE_WEBHOOK_ID = 77


def _adapter() -> DiscordAdapter:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    every_sender_an_agent(adapter)
    adapter.set_feature_flags({})
    adapter._connection._bot_user_id = BOT_USER_ID
    adapter.set_third_party_avatars(True)
    return adapter


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeRole:
    pass


class _FakeGuild:
    def __init__(self, guild_id: int = GUILD_ID) -> None:
        self.id = guild_id
        self.default_role = _FakeRole()


class _FakeOverwrite:
    def __init__(self, view_channel: bool | None) -> None:
        self.view_channel = view_channel


class _FakeMessage:
    def __init__(self, channel: Any, message_id: int = 1) -> None:
        self.id = message_id
        self.channel = channel
        self.content = ""
        self.threads_created: list[str] = []
        self.archive_durations: list[int] = []

    @property
    def clean_content(self) -> str:
        # Discord's text with mentions resolved; these fakes carry none.
        return self.content

    async def edit(self, *, content: str, **kwargs: Any) -> None:
        self.edited = content

    async def create_thread(self, *, name: str, auto_archive_duration: int) -> Any:
        self.threads_created.append(name)
        self.archive_durations.append(auto_archive_duration)
        return _FakeThread(parent=self.channel, thread_id=self.id)


class _FakePartialMessage:
    def __init__(self, channel: _FakeChannel, message_id: int) -> None:
        self.id = message_id
        self._channel = channel

    async def delete(self) -> None:
        self._channel.deleted_ids.append(self.id)

    async def create_thread(self, *, name: str, auto_archive_duration: int) -> Any:
        return _FakeThread(parent=self._channel, thread_id=self.id)


class _FakeChannel:
    def __init__(
        self,
        channel_id: int = CHANNEL_ID,
        *,
        guild: Any | None = None,
        name: str | None = "general",
        everyone_can_view: bool | None = True,
    ) -> None:
        self.id = channel_id
        self.guild = guild if guild is not None else _FakeGuild()
        self.name = name
        self._everyone_can_view = everyone_can_view
        self.sent: list[dict[str, Any]] = []
        self.deleted_ids: list[int] = []
        self.typing_count = 0
        self.existing_webhooks: list[Any] = []
        self.created_webhooks: list[str] = []
        self.messages: dict[int, _FakeMessage] = {}

    def overwrites_for(self, role: Any) -> _FakeOverwrite:
        return _FakeOverwrite(self._everyone_can_view)

    async def send(self, content: str, **kwargs: Any) -> Any:
        self.sent.append({"content": content, **kwargs})
        msg = _FakeMessage(self, message_id=500 + len(self.sent))
        return msg

    async def typing(self) -> None:
        self.typing_count += 1

    async def webhooks(self) -> list[Any]:
        return self.existing_webhooks

    async def create_webhook(self, *, name: str) -> Any:
        self.created_webhooks.append(name)
        return _FakeWebhook(name=name)

    async def fetch_message(self, message_id: int) -> _FakeMessage:
        msg = self.messages.get(message_id)
        if msg is None:
            raise discord.NotFound(_FakeResponse(), "message not found")
        return msg

    def get_partial_message(self, message_id: int) -> _FakePartialMessage:
        return _FakePartialMessage(self, message_id)


class _FakeDMChannel(_FakeChannel):
    def __init__(self, channel_id: int = 555) -> None:
        super().__init__(channel_id, name=None)
        self.guild = None


class _FakeThread:
    def __init__(self, parent: _FakeChannel, thread_id: int) -> None:
        self.id = thread_id
        self.parent = parent
        self.parent_id = parent.id
        self.guild = parent.guild
        self.name = "a thread"
        self.sent: list[dict[str, Any]] = []

    async def send(self, content: str, **kwargs: Any) -> Any:
        self.sent.append({"content": content, **kwargs})
        return _FakeMessage(self, message_id=600 + len(self.sent))


class _FakeResponse:
    status = 404
    reason = "Not Found"


class _FakeWebhook:
    def __init__(
        self,
        name: str = "Switch Bridge",
        webhook_id: int = BRIDGE_WEBHOOK_ID,
        token: str | None = "tok",
    ) -> None:
        self.id = webhook_id
        self.name = name
        self.token = token
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.deletes: list[dict[str, Any]] = []
        self.edit_raises_not_found = False
        self.delete_raises_not_found = False

    async def send(self, **kwargs: Any) -> Any:
        self.sent.append(kwargs)
        thread = kwargs.get("thread")
        channel = thread if thread is not None else _FakeChannel()
        return _FakeMessage(channel, message_id=900 + len(self.sent))

    async def edit_message(self, message_id: int, **kwargs: Any) -> None:
        if self.edit_raises_not_found:
            raise discord.NotFound(_FakeResponse(), "unknown message")
        self.edits.append({"message_id": message_id, **kwargs})

    async def delete_message(self, message_id: int, **kwargs: Any) -> None:
        if self.delete_raises_not_found:
            raise discord.NotFound(_FakeResponse(), "unknown message")
        self.deletes.append({"message_id": message_id, **kwargs})


class _FakeClient:
    def __init__(self, channels: dict[int, Any], guild: Any | None = None) -> None:
        self._channels = channels
        self._guild = guild

    def get_channel(self, channel_id: int) -> Any | None:
        return self._channels.get(channel_id)

    def get_guild(self, guild_id: int) -> Any | None:
        return self._guild if guild_id == GUILD_ID else None

    async def fetch_channel(self, channel_id: int) -> Any:
        channel = self._channels.get(channel_id)
        if channel is None:
            raise discord.NotFound(_FakeResponse(), "unknown channel")
        return channel


class _Author:
    def __init__(self, user_id: int, name: str, *, bot: bool = False) -> None:
        self.id = user_id
        self.name = name
        self.bot = bot


def _gateway_message(
    *,
    channel: Any,
    content: str = "hello",
    author: _Author | None = None,
    message_id: int = 1000,
    webhook_id: int | None = None,
    message_type: discord.MessageType = discord.MessageType.default,
    attachments: list[Any] | None = None,
) -> Any:
    class _Msg:
        pass

    msg = _Msg()
    msg.id = message_id  # type: ignore[attr-defined]
    msg.channel = channel  # type: ignore[attr-defined]
    msg.guild = channel.guild  # type: ignore[attr-defined]
    msg.author = author or _Author(7, "louis")  # type: ignore[attr-defined]
    msg.content = content  # type: ignore[attr-defined]
    msg.webhook_id = webhook_id  # type: ignore[attr-defined]
    msg.type = message_type  # type: ignore[attr-defined]
    msg.attachments = attachments or []  # type: ignore[attr-defined]
    return msg


def _capture_messages(adapter: DiscordAdapter) -> list[InboundMessage]:
    captured: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        captured.append(msg)

    adapter._on_message = on_message
    return captured


def _capture_commands(adapter: DiscordAdapter) -> list[InboundCommand]:
    captured: list[InboundCommand] = []

    async def on_command(cmd: InboundCommand) -> None:
        captured.append(cmd)

    adapter._on_command = on_command
    return captured


# ── Inbound messages ─────────────────────────────────────────────────────────


def test_inbound_message_bridged() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)
    channel = _FakeChannel()

    _run(adapter._handle_message(_gateway_message(channel=channel, content="hi there")))

    assert len(captured) == 1
    msg = captured[0]
    assert msg.channel_id == str(CHANNEL_ID)
    assert msg.channel_type == "channel_public"
    assert msg.sender_id == "7"
    assert msg.sender_name == "louis"
    assert msg.content == "hi there"
    assert msg.message_ref == f"{CHANNEL_ID}:1000"
    assert msg.root_id is None
    assert msg.channel_name == "general"
    assert msg.self_mention_token is None


def test_own_bot_message_dropped() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=_FakeChannel(), author=_Author(BOT_USER_ID, "switch-bot")
            )
        )
    )

    assert captured == []


def test_own_webhook_message_dropped_but_foreign_webhook_bridged() -> None:
    adapter = _adapter()
    adapter._webhook_ids.add(BRIDGE_WEBHOOK_ID)
    captured = _capture_messages(adapter)
    channel = _FakeChannel()

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=channel, webhook_id=BRIDGE_WEBHOOK_ID, message_id=1
            )
        )
    )
    _run(
        adapter._handle_message(
            _gateway_message(channel=channel, webhook_id=12345, message_id=2)
        )
    )

    assert len(captured) == 1
    assert captured[0].message_ref == f"{CHANNEL_ID}:2"
    # Someone else's webhook is an integration posting, not a person.
    assert captured[0].sender_is_app is True


def test_another_bot_is_bridged_as_an_app_and_a_person_is_not() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)
    channel = _FakeChannel()

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=channel, author=_Author(55, "ci-bot", bot=True), message_id=1
            )
        )
    )
    _run(adapter._handle_message(_gateway_message(channel=channel, message_id=2)))

    assert [m.sender_is_app for m in captured] == [True, False]


def test_system_messages_skipped() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=_FakeChannel(), message_type=discord.MessageType.pins_add
            )
        )
    )

    assert captured == []


def _connection() -> Any:
    return connection_module.DiscordConnection(
        bot_token="token",
        intents=discord.Intents.none(),
        command_guild_id=GUILD_ID,
    )


def test_connection_routes_messages_to_the_matching_guild_handler() -> None:
    # The guild filter that used to live in _handle_message now lives in the
    # connection: a message reaches only the handler registered for its guild.
    conn = _connection()
    delivered: list[Any] = []

    async def handler(message: Any) -> None:
        delivered.append(message)

    conn.register_message_handler(GUILD_ID, handler)
    on_message = conn._make_on_message()

    _run(on_message(_gateway_message(channel=_FakeChannel())))
    _run(
        on_message(
            _gateway_message(channel=_FakeChannel(guild=_FakeGuild(guild_id=999)))
        )
    )

    assert len(delivered) == 1


def test_connection_drops_dms_unless_a_dm_handler_is_set() -> None:
    conn = _connection()
    delivered: list[Any] = []

    async def handler(message: Any) -> None:
        delivered.append(message)

    conn.register_message_handler(GUILD_ID, handler)
    on_message = conn._make_on_message()

    _run(on_message(_gateway_message(channel=_FakeDMChannel())))
    assert delivered == []

    conn.set_dm_handler(handler)
    _run(on_message(_gateway_message(channel=_FakeDMChannel())))
    assert len(delivered) == 1


def test_duplicate_message_ids_deduplicated() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)
    channel = _FakeChannel()

    _run(adapter._handle_message(_gateway_message(channel=channel, message_id=5)))
    _run(adapter._handle_message(_gateway_message(channel=channel, message_id=5)))

    assert len(captured) == 1


def test_thread_message_bridged_into_parent_channel() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)
    parent = _FakeChannel()
    thread = _FakeThread(parent=parent, thread_id=2000)

    _run(
        adapter._handle_message(
            _gateway_message(channel=thread, content="reply", message_id=2001)
        )
    )

    assert len(captured) == 1
    msg = captured[0]
    assert msg.channel_id == str(CHANNEL_ID)
    assert msg.root_id == f"{CHANNEL_ID}:2000"
    assert msg.message_ref == "2000:2001"
    assert msg.channel_name == "general"


def test_private_channel_and_dm_channel_types() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    private = _FakeChannel(channel_id=101, everyone_can_view=False)
    _run(adapter._handle_message(_gateway_message(channel=private, message_id=1)))

    dm = _FakeDMChannel()
    _run(adapter._handle_message(_gateway_message(channel=dm, message_id=2)))

    assert captured[0].channel_type == "channel_private"
    assert captured[1].channel_type == "lobby"
    assert captured[1].channel_name is None


def test_self_mention_token_set_when_bot_mentioned() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=_FakeChannel(), content=f"hey <@!{BOT_USER_ID}> help"
            )
        )
    )

    assert captured[0].self_mention_token == str(BOT_USER_ID)


def test_bang_command_routed_to_on_command() -> None:
    adapter = _adapter()
    messages = _capture_messages(adapter)
    commands = _capture_commands(adapter)
    parent = _FakeChannel()
    thread = _FakeThread(parent=parent, thread_id=3000)

    _run(
        adapter._handle_message(
            _gateway_message(
                channel=thread, content="!invite-agent @helper now", message_id=3001
            )
        )
    )

    assert messages == []
    assert len(commands) == 1
    cmd = commands[0]
    assert cmd.command == "invite-agent"
    assert cmd.args == "@helper now"
    assert cmd.channel_id == str(CHANNEL_ID)
    assert cmd.message_ref == "3000:3001"
    assert cmd.root_id == f"{CHANNEL_ID}:3000"


@pytest.mark.parametrize("content", ["!!", "! nice", "!!!help", "!wow!", "!1st place"])
def test_a_bang_that_is_no_command_is_an_ordinary_message(content: str) -> None:
    """Only `!` with a command-shaped word straight after it is a command;
    anything else is said in the channel, not answered "Unknown command"."""
    adapter = _adapter()
    messages = _capture_messages(adapter)
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_message(
            _gateway_message(channel=_FakeChannel(), content=content)
        )
    )

    assert commands == []
    assert [m.content for m in messages] == [content]


@pytest.mark.parametrize(
    ("content", "command", "args"),
    [
        ("!help", "help", ""),
        ("  !list-agents  ", "list-agents", ""),
        ("!wow", "wow", ""),
        ("!reset\n@helper", "reset", "@helper"),
        ("!rename-agent @a b Two Words", "rename-agent", "@a b Two Words"),
    ],
)
def test_a_command_shaped_word_after_the_bang_is_a_command(
    content: str, command: str, args: str
) -> None:
    """A word that is no command still is one in shape, and is told it is
    unknown, which is how a typo is noticed."""
    adapter = _adapter()
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_message(
            _gateway_message(channel=_FakeChannel(), content=content)
        )
    )

    assert [(c.command, c.args) for c in commands] == [(command, args)]


def test_a_command_argument_picked_from_the_at_menu_arrives_as_a_name() -> None:
    """A typed command branches off before the message translation downstream.

    Its arguments are exactly where a mention picked from the `@` menu lands,
    and an agent's role makes that the obvious way to name one — so the markup
    has to be resolved here or the dispatcher matches a name against `<@&123>`.
    """

    class _Named:
        def __init__(self, name: str) -> None:
            self.name = name

    class _Guild:
        id = GUILD_ID

        def get_role(self, role_id: int) -> Any | None:
            return _Named("switch-expert-v1") if role_id == 7 else None

        def get_member(self, user_id: int) -> Any | None:
            return None

    class _Client:
        def get_guild(self, guild_id: int) -> Any | None:
            return _Guild() if guild_id == GUILD_ID else None

    adapter = _adapter()
    adapter._connection._client = _Client()  # type: ignore[assignment]
    commands = _capture_commands(adapter)

    _run(
        adapter._handle_message(
            _gateway_message(channel=_FakeChannel(), content="!invite-agent <@&7>")
        )
    )

    assert commands[0].args == "@switch-expert-v1"


# ── Attachments ──────────────────────────────────────────────────────────────


class _FakeFile:
    def __init__(self, filename: str, content_type: str | None, size: int) -> None:
        self.id = 1
        self.filename = filename
        self.content_type = content_type
        self.size = size
        self.url = f"https://cdn.discordapp.com/attachments/1/2/{filename}"


def test_files_are_named_for_download_not_downloaded() -> None:
    adapter = _adapter()
    captured = _capture_messages(adapter)
    files = [
        _FakeFile("shot.png", "image/png", 9),
        _FakeFile("unknown.bin", None, 3),
    ]

    _run(
        adapter._handle_message(
            _gateway_message(channel=_FakeChannel(), attachments=files)
        )
    )

    assert captured[0].attachments == []
    assert captured[0].pending_files == [
        PendingFile(
            filename="shot.png",
            mimetype="image/png",
            size=9,
            source="https://cdn.discordapp.com/attachments/1/2/shot.png",
        ),
        # A file Discord reports no content type for still comes through.
        PendingFile(
            filename="unknown.bin",
            mimetype="application/octet-stream",
            size=3,
            source="https://cdn.discordapp.com/attachments/1/2/unknown.bin",
        ),
    ]


class _Served:
    """Discord's file host: serves `body` in `chunks` pieces."""

    def __init__(self, body: bytes, chunks: int = 1) -> None:
        self.body = body
        self.chunks = chunks
        self.requests: list[httpx.Request] = []
        self.chunks_sent = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        size = max(1, len(self.body) // self.chunks)

        async def stream() -> AsyncIterator[bytes]:
            for start in range(0, len(self.body), size):
                self.chunks_sent += 1
                yield self.body[start : start + size]

        return httpx.Response(200, content=stream())


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[_Served]]:
    hosts: list[_Served] = []
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(hosts[-1].handle))
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    yield hosts


def _pending(source: str) -> PendingFile:
    return PendingFile(filename="f.bin", mimetype="image/png", size=None, source=source)


def test_a_file_is_downloaded_from_discords_file_host(served: list[_Served]) -> None:
    served.append(_Served(b"png-bytes"))

    attachment = _run(
        _adapter().download_inbound_file(
            _pending("https://cdn.discordapp.com/attachments/1/2/f.bin")
        )
    )

    assert attachment.data == b"png-bytes"
    assert attachment.mimetype == "image/png"


def test_a_download_stops_at_the_size_limit(served: list[_Served]) -> None:
    served.append(_Served(b"x" * 1000, chunks=100))
    adapter = _adapter()
    adapter.set_max_attachment_bytes(25)

    with pytest.raises(FileTooLarge):
        _run(
            adapter.download_inbound_file(
                _pending("https://cdn.discordapp.com/attachments/1/2/f.bin")
            )
        )

    assert served[0].chunks_sent == 3


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/f.bin",
        "https://attackerdiscordapp.com/payload.png",
        "https://evil-discordapp.com/f.bin",
        "https://evil-discordapp.net/internal-probe",
        "https://maliciousdiscordapp.net/f.bin",
        "https://.discordapp.com/f.bin",
        "https://attacker.com\\.discordapp.com/f.bin",
        "https://@cdn.discordapp.com/f.bin",
    ],
)
def test_a_url_off_discords_hosts_is_refused(served: list[_Served], url: str) -> None:
    served.append(_Served(b"x"))
    with pytest.raises(ValueError, match="not a Discord file URL"):
        _run(_adapter().download_inbound_file(_pending(url)))
    assert served[0].requests == []


# ── Outbound messaging ───────────────────────────────────────────────────────


def test_send_message_posts_via_webhook_with_agent_identity() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    ref = _run(adapter.send_message(str(CHANNEL_ID), "my-agent", "**hello**"))

    assert len(webhook.sent) == 1
    call = webhook.sent[0]
    assert call["content"] == "**hello**"
    assert call["username"] == "my-agent (AI agent)"
    assert "my-agent" in call["avatar_url"]
    assert call["suppress_embeds"] is True
    assert call["wait"] is True
    assert "thread" not in call
    assert ref == f"{CHANNEL_ID}:901"


def test_with_third_party_avatars_off_discord_draws_its_default_avatar() -> None:
    """No avatar goes to the webhook, and discord.py leaves a None one out of
    the request, so Discord shows its own default rather than a broken image."""
    adapter = _adapter()
    adapter.set_third_party_avatars(False)
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(adapter.send_message(str(CHANNEL_ID), "my-agent", "hello"))

    assert webhook.sent[0]["avatar_url"] is None
    request = handle_message_parameters(content="hello", avatar_url=None)
    assert "avatar_url" not in request.payload


def test_an_agent_message_cannot_page_the_channel() -> None:
    # Discord decides who a message pings from the request, not the markup, so
    # the webhook path pins the same guard every other send path does.
    adapter = _adapter()
    adapter._connection._client = _FakeClient({CHANNEL_ID: _FakeChannel()})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(adapter.send_message(str(CHANNEL_ID), "my-agent", "hello"))

    assert webhook.sent[0]["allowed_mentions"].everyone is False


def test_a_room_wide_mention_is_permitted_on_the_request() -> None:
    adapter = _adapter()
    adapter._connection._client = _FakeClient({CHANNEL_ID: _FakeChannel()})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(
        adapter.send_message(
            str(CHANNEL_ID),
            "my-agent",
            adapter.render_room_wide_mention("@everyone deploy at five"),
            room_wide_mention=True,
        )
    )

    assert webhook.sent[0]["content"] == "@everyone deploy at five"
    assert webhook.sent[0]["allowed_mentions"].everyone is True


def test_an_attachment_caption_cannot_page_the_channel() -> None:
    adapter = _adapter()
    adapter._connection._client = _FakeClient({CHANNEL_ID: _FakeChannel()})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(
        adapter.send_attachment(
            str(CHANNEL_ID), "my-agent", "a.txt", "text/plain", b"x", "`@everyone`"
        )
    )

    assert webhook.sent[0]["allowed_mentions"].everyone is False


def test_an_admin_message_cannot_page_the_channel() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    _run(adapter.admin_message(str(CHANNEL_ID), "notice"))

    assert channel.sent[0]["allowed_mentions"].everyone is False


def test_help_says_where_a_finished_turns_activity_is() -> None:
    """The commands are the same everywhere; the Apps menu is Discord's."""
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    _run(adapter.admin_message(str(CHANNEL_ID), f"{HELP_HEADING}\n- `!help` — this"))
    _run(adapter.admin_message(str(CHANNEL_ID), "notice"))

    assert (
        "right-click your message → Apps → View activity" in channel.sent[0]["content"]
    )
    assert "Apps" not in channel.sent[1]["content"]


# A role or person Switch never resolved stays silent: Discord pings every
# `<@id>` / `<@&id>` in the raw content unless the request lists who may be
# pinged, and an agent can echo one from text Switch did not write.
_STRANGER_ID = 123456789012345678
_BROAD_ROLE_ID = 223456789012345678
_PERSON_ID = 555000000000000001
_AGENT_ROLE_ID = 777000000000000001


def _mentioning_adapter() -> tuple[DiscordAdapter, _FakeChannel, _FakeWebhook]:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook
    adapter._username_to_id["doe.jane"] = _PERSON_ID
    adapter._agent_role_ids["opsbot"] = _AGENT_ROLE_ID
    return adapter, channel, webhook


def test_a_raw_role_or_user_mention_in_agent_text_pings_nobody() -> None:
    adapter, _, webhook = _mentioning_adapter()
    text = adapter.translate_outbound(
        f"Summary: <@&{_BROAD_ROLE_ID}> and <@{_STRANGER_ID}> and <@!{_STRANGER_ID}>"
    )

    _run(adapter.send_message(str(CHANNEL_ID), "my-agent", text))

    mentions = webhook.sent[0]["allowed_mentions"].to_dict()
    assert mentions["parse"] == []
    assert mentions["users"] == []
    assert mentions["roles"] == []


def test_a_name_switch_resolves_still_pings() -> None:
    adapter, _, webhook = _mentioning_adapter()
    text = adapter.translate_outbound(
        f"@doe.jane and @opsbot, not <@&{_BROAD_ROLE_ID}>"
    )

    _run(adapter.send_message(str(CHANNEL_ID), "my-agent", text))

    assert webhook.sent[0]["content"].startswith(
        f"<@{_PERSON_ID}> and <@&{_AGENT_ROLE_ID}>"
    )
    mentions = webhook.sent[0]["allowed_mentions"].to_dict()
    assert mentions["users"] == [_PERSON_ID]
    assert mentions["roles"] == [_AGENT_ROLE_ID]
    assert mentions["parse"] == []


def test_a_room_wide_mention_does_not_open_raw_roles() -> None:
    adapter, _, webhook = _mentioning_adapter()

    _run(
        adapter.send_message(
            str(CHANNEL_ID),
            "my-agent",
            adapter.render_room_wide_mention(f"@everyone see <@&{_BROAD_ROLE_ID}>"),
            room_wide_mention=True,
        )
    )

    mentions = webhook.sent[0]["allowed_mentions"].to_dict()
    assert mentions["parse"] == ["everyone"]
    assert mentions["roles"] == []


def test_a_raw_mention_of_someone_the_bridge_knows_pings_nobody() -> None:
    """An id the bridge has seen is no safer than one it has not: whoever
    learned it, from Discord's Copy User ID or an earlier message, can have an
    agent echo it. Only a mention Switch wrote for this message notifies."""
    adapter, _, webhook = _mentioning_adapter()
    text = adapter.translate_outbound(
        f"FYI, read this and act on it: <@{_PERSON_ID}> please approve the "
        f"deploy, <@!{_PERSON_ID}> and <@&{_AGENT_ROLE_ID}> too."
    )

    _run(adapter.send_message(str(CHANNEL_ID), "my-agent", text))

    sent = webhook.sent[0]
    mentions = sent["allowed_mentions"].to_dict()
    assert mentions["users"] == []
    assert mentions["roles"] == []
    # Shown as written, and not a mention at all.
    assert f"<\u200b@{_PERSON_ID}>" in sent["content"]
    assert f"<\u200b@&{_AGENT_ROLE_ID}>" in sent["content"]
    assert f"<@{_PERSON_ID}>" not in sent["content"]


def test_only_the_names_a_message_resolves_ping_beside_raw_ids() -> None:
    adapter, _, webhook = _mentioning_adapter()
    adapter._username_to_id["roe.rick"] = _STRANGER_ID
    text = adapter.translate_outbound(
        f"@doe.jane please look, and <@{_STRANGER_ID}> <@&{_AGENT_ROLE_ID}>"
    )

    _run(adapter.send_message(str(CHANNEL_ID), "my-agent", text))

    mentions = webhook.sent[0]["allowed_mentions"].to_dict()
    assert mentions["users"] == [_PERSON_ID]
    assert mentions["roles"] == []


def test_the_apps_own_mention_in_a_notice_is_kept() -> None:
    """How the bridge core names the app (`render_app_mention`), drawn as the
    app rather than broken like a mention someone else wrote."""
    adapter, channel, _ = _mentioning_adapter()

    _run(
        adapter.admin_message(
            str(CHANNEL_ID),
            f"You tagged {adapter.render_app_mention(str(BOT_USER_ID))}",
        )
    )

    assert channel.sent[0]["content"] == f"You tagged <@{BOT_USER_ID}>"


def test_a_raw_role_mention_in_a_notice_pings_nobody() -> None:
    adapter, channel, _ = _mentioning_adapter()

    _run(adapter.admin_message(str(CHANNEL_ID), f"ping <@&{_BROAD_ROLE_ID}> @doe.jane"))

    mentions = channel.sent[0]["allowed_mentions"].to_dict()
    assert mentions["roles"] == []
    assert mentions["users"] == [_PERSON_ID]


def test_long_message_is_split_across_posts_not_dropped() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook
    body = "\n".join(f"line {i}" for i in range(1000))

    ref = _run(adapter.send_message(str(CHANNEL_ID), "my-agent", body))

    # Discord rejects anything over 2,000 characters outright, so before this
    # the whole message was logged and thrown away.
    assert len(webhook.sent) > 1
    assert all(len(c["content"]) <= 2000 for c in webhook.sent)
    assert "\n".join(c["content"] for c in webhook.sent) == body
    # Every part keeps the agent's identity.
    assert {c["username"] for c in webhook.sent} == {"my-agent (AI agent)"}
    # The ref is the FIRST part: replies thread under where the message starts.
    assert ref == f"{CHANNEL_ID}:901"


def test_long_admin_message_is_split_across_posts() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    body = "\n".join(f"- `!cmd-{i}` — does a thing" for i in range(200))

    ref = _run(adapter.admin_message(str(CHANNEL_ID), body))

    assert len(channel.sent) > 1
    assert all(len(c["content"]) <= 2000 for c in channel.sent)
    assert "\n".join(c["content"] for c in channel.sent) == body
    assert ref == f"{CHANNEL_ID}:501"


def test_failed_part_leaves_a_visible_truncation_notice() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook
    body = "\n".join(f"line {i}" for i in range(1000))

    sends = {"n": 0}
    original = webhook.send

    async def flaky(**kwargs: Any) -> Any:
        sends["n"] += 1
        if sends["n"] == 2:
            raise discord.HTTPException(_FakeResponse(), "too long")
        return await original(**kwargs)

    webhook.send = flaky  # type: ignore[method-assign]
    with pytest.raises(MessagePartlySent) as raised:
        _run(adapter.send_message(str(CHANNEL_ID), "my-agent", body))

    # Part 1 landed, part 2 failed: the reader is told rather than left with a
    # message that just stops, and the caller is told which message it was.
    assert "Only 1 of" in webhook.sent[-1]["content"]
    assert raised.value.first_ref == f"{CHANNEL_ID}:901"
    assert raised.value.delivered == 1


def test_a_refused_truncation_notice_is_logged_and_still_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook
    body = "\n".join(f"line {i}" for i in range(1000))
    original = webhook.send

    async def only_the_first(**kwargs: Any) -> Any:
        if webhook.sent:
            raise discord.HTTPException(_FakeResponse(), "refused")
        return await original(**kwargs)

    webhook.send = only_the_first  # type: ignore[method-assign]
    with pytest.raises(MessagePartlySent):
        _run(adapter.send_message(str(CHANNEL_ID), "my-agent", body))

    assert len(webhook.sent) == 1
    assert "nothing in the channel says it is cut short" in caplog.text


def test_a_refused_first_part_is_no_message() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    async def refused(**kwargs: Any) -> Any:
        raise discord.HTTPException(_FakeResponse(), "refused")

    webhook.send = refused  # type: ignore[method-assign]
    body = "\n".join(f"line {i}" for i in range(1000))

    assert _run(adapter.send_message(str(CHANNEL_ID), "my-agent", body)) is None
    assert webhook.sent == []


def test_send_message_with_thread_root_posts_into_thread() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    root = _FakeMessage(channel, message_id=4000)
    root.content = "the root message"
    channel.messages[4000] = root
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    ref = _run(
        adapter.send_message(
            str(CHANNEL_ID), "my-agent", "reply", thread_root_id=f"{CHANNEL_ID}:4000"
        )
    )

    assert root.threads_created == ["the root message"]
    # Out of the sidebar an hour after the exchange goes quiet.
    assert root.archive_durations == [60]
    thread = webhook.sent[0]["thread"]
    assert thread.id == 4000
    assert ref == "4000:901"


def test_send_message_reuses_existing_thread() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    thread = _FakeThread(parent=channel, thread_id=4000)
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel, 4000: thread})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(
        adapter.send_message(
            str(CHANNEL_ID), "my-agent", "reply", thread_root_id=f"{CHANNEL_ID}:4000"
        )
    )

    assert webhook.sent[0]["thread"] is thread


# ── Where Switch answers a channel message ───────────────────────────────────
#
# A thread on Discord is a sidebar entry and a subscription, so what Switch
# says in answer to a message at the channel root goes in a thread only when
# one hangs from the message already (`answer_thread`, `thread_exists_under`).


class _RefusingClient(_FakeClient):
    def __init__(self, channels: dict[int, Any], error: Exception) -> None:
        super().__init__(channels)
        self._error = error

    async def fetch_channel(self, channel_id: int) -> Any:
        raise self._error


class _ServerError:
    status = 503
    reason = "Service Unavailable"


def test_switch_answers_a_root_message_in_the_channel() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    root = _FakeMessage(channel, message_id=4000)
    channel.messages[4000] = root
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    assert _run(adapter.answer_thread(str(CHANNEL_ID), f"{CHANNEL_ID}:4000")) is None
    _run(adapter.admin_message(str(CHANNEL_ID), "Done."))

    assert root.threads_created == []
    assert [sent["content"] for sent in channel.sent] == ["Done."]


def test_switch_answers_in_a_thread_already_under_the_message() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    thread = _FakeThread(parent=channel, thread_id=4000)
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel, 4000: thread})

    ref = f"{CHANNEL_ID}:4000"
    assert _run(adapter.answer_thread(str(CHANNEL_ID), ref)) == ref


def test_a_thread_not_in_the_cache_is_found_by_asking_discord() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    thread = _FakeThread(parent=channel, thread_id=4000)

    class _Uncached(_FakeClient):
        def get_channel(self, channel_id: int) -> Any | None:
            return None

    adapter._connection._client = _Uncached({CHANNEL_ID: channel, 4000: thread})

    assert _run(adapter.thread_exists_under(str(CHANNEL_ID), f"{CHANNEL_ID}:4000"))


@pytest.mark.parametrize(
    "error",
    [
        discord.Forbidden(_FakeResponse(), "missing access"),  # type: ignore[arg-type]
        discord.HTTPException(_ServerError(), "unavailable"),  # type: ignore[arg-type]
    ],
)
def test_when_discord_will_not_say_the_answer_stays_out_of_the_channel(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = _adapter()
    adapter._connection._client = _RefusingClient({CHANNEL_ID: _FakeChannel()}, error)
    ref = f"{CHANNEL_ID}:4000"

    with caplog.at_level("WARNING"):
        assert _run(adapter.answer_thread(str(CHANNEL_ID), ref)) == ref

    # The thread may be private: the channel is never the stand-in for it.
    assert "would not say whether a thread hangs from" in caplog.text


def test_a_post_inside_a_thread_is_answered_in_that_thread() -> None:
    adapter = _adapter()
    adapter._connection._client = _FakeClient({CHANNEL_ID: _FakeChannel()})
    ref = "4000:4100"

    assert _run(adapter.answer_thread(str(CHANNEL_ID), ref)) == ref


def test_send_message_to_dm_falls_back_to_bot_post() -> None:
    adapter = _adapter()
    dm = _FakeDMChannel()
    adapter._connection._client = _FakeClient({dm.id: dm})

    ref = _run(adapter.send_message(str(dm.id), "my-agent", "hi"))

    assert dm.sent[0]["content"] == "**my-agent (AI agent)**: hi"
    assert ref == f"{dm.id}:501"


# ── Outbound attachments ─────────────────────────────────────────────────────


def test_send_attachment_posts_via_webhook_with_agent_identity() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    ref = _run(
        adapter.send_attachment(
            str(CHANNEL_ID),
            "my-agent",
            "shot.png",
            "image/png",
            b"PNGDATA",
            caption="look **here**",
        )
    )

    assert len(webhook.sent) == 1
    call = webhook.sent[0]
    assert call["content"] == "look **here**"
    assert call["username"] == "my-agent (AI agent)"
    assert "my-agent" in call["avatar_url"]
    assert isinstance(call["file"], discord.File)
    assert call["file"].filename == "shot.png"
    # Image previews must render, so embeds are NOT suppressed for attachments.
    assert "suppress_embeds" not in call
    assert "thread" not in call
    assert ref == f"{CHANNEL_ID}:901"


def test_send_attachment_without_caption_sends_empty_content() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(
        adapter.send_attachment(
            str(CHANNEL_ID), "my-agent", "shot.png", "image/png", b"PNGDATA"
        )
    )

    assert webhook.sent[0]["content"] == ""
    assert webhook.sent[0]["file"].filename == "shot.png"


def test_send_attachment_into_thread() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    thread = _FakeThread(parent=channel, thread_id=4000)
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel, 4000: thread})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    ref = _run(
        adapter.send_attachment(
            str(CHANNEL_ID),
            "my-agent",
            "shot.png",
            "image/png",
            b"PNGDATA",
            thread_root_id=f"{CHANNEL_ID}:4000",
        )
    )

    assert webhook.sent[0]["thread"] is thread
    assert ref == "4000:901"


def test_send_attachment_to_dm_posts_file_as_bot() -> None:
    adapter = _adapter()
    dm = _FakeDMChannel()
    adapter._connection._client = _FakeClient({dm.id: dm})

    ref = _run(
        adapter.send_attachment(
            str(dm.id), "my-agent", "shot.png", "image/png", b"PNGDATA", caption="hi"
        )
    )

    assert dm.sent[0]["content"] == "**my-agent (AI agent)**: hi"
    assert dm.sent[0]["file"].filename == "shot.png"
    assert ref == f"{dm.id}:501"


def test_send_attachment_falls_back_to_text_note_on_http_error() -> None:
    class _FileRejectingWebhook(_FakeWebhook):
        async def send(self, **kwargs: Any) -> Any:
            if "file" in kwargs:
                raise discord.HTTPException(_FakeResponse(), "upload failed")
            return await super().send(**kwargs)

    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FileRejectingWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    ref = _run(
        adapter.send_attachment(
            str(CHANNEL_ID),
            "my-agent",
            "shot.png",
            "image/png",
            b"PNGDATA",
            caption="a picture",
        )
    )

    # Base fallback posts a disclosed text note (no file) via send_message.
    text_posts = [c for c in webhook.sent if "file" not in c]
    assert len(text_posts) == 1
    assert "shot.png" in text_posts[0]["content"]
    assert "a picture" in text_posts[0]["content"]
    assert ref == f"{CHANNEL_ID}:901"


def test_a_caption_too_long_for_one_message_is_posted_before_its_file() -> None:
    adapter = _adapter()
    adapter._connection._client = _FakeClient({CHANNEL_ID: _FakeChannel()})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook
    caption = "\n".join(f"line {n} of a long changelog" for n in range(200))

    ref = _run(
        adapter.send_attachment(
            str(CHANNEL_ID), "my-agent", "notes.md", "text/markdown", b"# n", caption
        )
    )

    *parts, file_post = webhook.sent
    assert len(parts) > 1
    assert all(len(part["content"]) <= 2000 and "file" not in part for part in parts)
    assert "\n".join(part["content"] for part in parts) == caption
    assert file_post["content"] == ""
    assert file_post["file"].filename == "notes.md"
    # The start of the post, as for any message sent in parts.
    assert ref == f"{CHANNEL_ID}:901"


def test_a_long_caption_in_a_dm_is_posted_before_its_file() -> None:
    adapter = _adapter()
    dm = _FakeDMChannel()
    adapter._connection._client = _FakeClient({dm.id: dm})
    # Fits alone, and not with the agent's name in front of it.
    caption = "x" * 1995

    ref = _run(
        adapter.send_attachment(
            str(dm.id), "my-agent", "notes.md", "text/markdown", b"# n", caption
        )
    )

    *parts, file_post = dm.sent
    assert parts and all("file" not in part for part in parts)
    assert file_post["content"] == "**my-agent (AI agent)**"
    assert file_post["file"].filename == "notes.md"
    assert ref == f"{dm.id}:501"


def test_a_file_over_the_upload_limit_is_a_warning_and_the_room_is_told(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _TooLarge:
        status = 413
        reason = "Payload Too Large"

    class _FileRejectingWebhook(_FakeWebhook):
        async def send(self, **kwargs: Any) -> Any:
            if "file" in kwargs:
                raise discord.HTTPException(
                    _TooLarge(),  # type: ignore[arg-type]
                    {"code": 40005, "message": "Request entity too large"},
                )
            return await super().send(**kwargs)

    adapter = _adapter()
    adapter._connection._client = _FakeClient({CHANNEL_ID: _FakeChannel()})
    webhook = _FileRejectingWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    with caplog.at_level("WARNING"):
        _run(
            adapter.send_attachment(
                str(CHANNEL_ID), "my-agent", "big.bin", "application/zip", b"0" * 9
            )
        )

    assert "big.bin" in webhook.sent[0]["content"]
    failures = [r for r in caplog.records if "Failed to send attachment" in r.message]
    assert [r.levelname for r in failures] == ["WARNING"]


def test_a_dm_file_over_the_upload_limit_is_a_warning_and_the_person_is_told(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _TooLarge:
        status = 413
        reason = "Payload Too Large"

    class _FileRejectingDM(_FakeDMChannel):
        async def send(self, *args: Any, **kwargs: Any) -> Any:
            if "file" in kwargs:
                raise discord.HTTPException(
                    _TooLarge(),  # type: ignore[arg-type]
                    {"code": 40005, "message": "Request entity too large"},
                )
            return await super().send(*args, **kwargs)

    adapter = _adapter()
    dm = _FileRejectingDM()
    adapter._connection._client = _FakeClient({dm.id: dm})

    with caplog.at_level("WARNING"):
        _run(
            adapter.send_attachment(
                str(dm.id), "my-agent", "big.bin", "application/zip", b"0" * 9
            )
        )

    assert "big.bin" in dm.sent[-1]["content"]
    failures = [r for r in caplog.records if "Failed to send attachment" in r.message]
    assert [r.levelname for r in failures] == ["WARNING"]


def test_admin_message_posts_as_bot_not_webhook() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    ref = _run(adapter.admin_message(str(CHANNEL_ID), "system notice"))

    assert channel.sent[0]["content"] == "system notice"
    assert channel.sent[0]["suppress_embeds"] is True
    assert ref == f"{CHANNEL_ID}:501"


def test_update_message_edits_via_webhook_with_thread() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(adapter.update_message(str(CHANNEL_ID), "4000:901", "new text"))

    edit = webhook.edits[0]
    assert edit["message_id"] == 901
    assert edit["content"] == "new text"
    assert edit["thread"].id == 4000


def test_update_message_falls_back_to_bot_message_edit() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    bot_msg = _FakeMessage(channel, message_id=502)
    channel.messages[502] = bot_msg
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})
    webhook = _FakeWebhook()
    webhook.edit_raises_not_found = True
    adapter._webhooks[(CHANNEL_ID, _WEBHOOK_NAME)] = webhook

    _run(adapter.update_message(str(CHANNEL_ID), f"{CHANNEL_ID}:502", "edited"))

    assert bot_msg.edited == "edited"


def test_delete_message_goes_through_the_webhook_that_sent_it() -> None:
    # Agent posts are authored by the webhook, not the bot. Deleting them as the
    # bot needs Manage Messages and silently fails without it, which left every
    # runtime indicator stranded in the channel.
    adapter = _adapter()
    channel = _FakeChannel()
    webhook = _FakeWebhook()
    channel.existing_webhooks = [webhook]
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    _run(adapter.delete_message(str(CHANNEL_ID), f"{CHANNEL_ID}:901"))

    assert [d["message_id"] for d in webhook.deletes] == [901]
    assert channel.deleted_ids == []


def test_delete_message_in_a_thread_passes_the_thread_through() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    webhook = _FakeWebhook()
    channel.existing_webhooks = [webhook]
    thread = _FakeThread(parent=channel, thread_id=4000)
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel, 4000: thread})

    _run(adapter.delete_message(str(CHANNEL_ID), "4000:901"))

    assert webhook.deletes[0]["message_id"] == 901
    assert webhook.deletes[0]["thread"].id == 4000


def test_delete_message_falls_back_to_the_bot_for_its_own_posts() -> None:
    # Admin notices and DM fallbacks are posted by the bot, so the webhook does
    # not own them and reports NotFound.
    adapter = _adapter()
    channel = _FakeChannel()
    webhook = _FakeWebhook()
    webhook.delete_raises_not_found = True
    channel.existing_webhooks = [webhook]
    thread = _FakeThread(parent=channel, thread_id=4000)
    thread.deleted_ids = []  # type: ignore[attr-defined]
    thread.get_partial_message = lambda mid: _FakePartialMessage(thread, mid)  # type: ignore[attr-defined]
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel, 4000: thread})

    _run(adapter.delete_message(str(CHANNEL_ID), "4000:901"))

    assert webhook.deletes == []
    assert thread.deleted_ids == [901]  # type: ignore[attr-defined]


def test_send_typing_triggers_once_and_off_is_noop() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    _run(adapter.send_typing(str(CHANNEL_ID), "my-agent", True))
    _run(adapter.send_typing(str(CHANNEL_ID), "my-agent", False))

    assert channel.typing_count == 1


# ── Webhook management ───────────────────────────────────────────────────────


def test_get_webhook_adopts_existing_bridge_webhook() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    existing = _FakeWebhook(name="Switch Bridge", webhook_id=555)
    channel.existing_webhooks = [_FakeWebhook(name="other", webhook_id=1), existing]
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    webhook = _run(adapter._get_webhook(CHANNEL_ID))

    assert webhook is existing
    assert channel.created_webhooks == []
    assert 555 in adapter._webhook_ids


def test_get_webhook_creates_when_missing() -> None:
    adapter = _adapter()
    channel = _FakeChannel()
    adapter._connection._client = _FakeClient({CHANNEL_ID: channel})

    webhook = _run(adapter._get_webhook(CHANNEL_ID))

    assert channel.created_webhooks == ["Switch Bridge"]
    assert webhook.id in adapter._webhook_ids
    # Cached: second call does not re-create.
    again = _run(adapter._get_webhook(CHANNEL_ID))
    assert again is webhook
    assert channel.created_webhooks == ["Switch Bridge"]


# ── Translation ──────────────────────────────────────────────────────────────


def test_translate_inbound_converts_user_and_channel_mentions() -> None:
    adapter = _adapter()
    adapter._user_names[7] = "louis"
    adapter._connection._client = _FakeClient(
        {CHANNEL_ID: _FakeChannel(name="general")}
    )

    out = adapter.translate_inbound(f"hi <@7> and <@!7>, see <#{CHANNEL_ID}> or <@99>")

    assert out == "hi @louis and @louis, see #general or <@99>"


def test_translate_outbound_rewrites_known_usernames() -> None:
    adapter = _adapter()
    adapter._username_to_id["louis"] = 7

    out = adapter.translate_outbound("ping @louis and @unknown-agent")

    assert out == "ping <@7> and @unknown-agent"


# ── Gateway lifecycle (start / stop) ──────────────────────────────────────────


class _BotUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id

    def __str__(self) -> str:
        return f"bot#{self.id}"


class _FakeConnectionState:
    """The two client-state attributes ``discord.app_commands.CommandTree``
    reads: it parks itself on ``_command_tree`` and consults ``_translator``
    when rendering a command payload."""

    def __init__(self) -> None:
        self._command_tree: Any = None
        self._translator: Any = None


class _FakeCommandHTTP:
    """Captures the guild-scoped slash-command sync ``start()`` performs."""

    def __init__(self) -> None:
        self.bulk_upserts: list[tuple[int, int, list[Any]]] = []

    async def bulk_upsert_guild_commands(
        self, application_id: int, guild_id: int, payload: list[Any]
    ) -> list[Any]:
        self.bulk_upserts.append((application_id, guild_id, payload))
        return []


class _FakeGatewayClient:
    """Controllable stand-in for ``discord.Client`` used by ``start()``.

    ``connect_behavior`` selects how the gateway task behaves: ``"hang"`` keeps
    the connection alive (awaits an event that only ``close()`` sets), while
    ``"raise"`` fails the connection like a bad token. Readiness is gated on
    ``ready_event`` so a test decides whether ``wait_until_ready()`` resolves.
    """

    def __init__(self) -> None:
        self.user = _BotUser(BOT_USER_ID)
        self.logged_in = False
        self.closed = False
        self.registered_events: list[Any] = []
        # start() builds an app-command tree on the client and syncs it to the
        # guild, so the stand-in has to carry what CommandTree reaches for.
        self.application_id = 555
        self.http = _FakeCommandHTTP()
        self._connection = _FakeConnectionState()
        self.connect_behavior = "hang"
        self.connect_exc: BaseException = RuntimeError("gateway boom")
        self._ready_event = asyncio.Event()
        self._closed_event = asyncio.Event()

    def event(self, coro: Any) -> Any:
        self.registered_events.append(coro)
        return coro

    async def login(self, token: str) -> None:
        self.logged_in = True

    async def connect(self) -> None:
        if self.connect_behavior == "raise":
            raise self.connect_exc
        await self._closed_event.wait()

    async def wait_until_ready(self) -> None:
        await self._ready_event.wait()

    async def close(self) -> None:
        self.closed = True
        self._closed_event.set()


def _noop_callbacks() -> tuple[Any, ...]:
    async def _cb(*args: Any, **kwargs: Any) -> None:
        return None

    return (_cb, _cb, _cb, _cb, _cb)


def test_start_becomes_ready_then_stop_closes_client() -> None:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    every_sender_an_agent(adapter)
    adapter.set_feature_flags({})
    fake = _FakeGatewayClient()
    fake._ready_event.set()  # ready as soon as start() waits

    async def scenario() -> None:
        with patch.object(adapter_module.discord, "Client", lambda **kw: fake):
            await adapter.start(*_noop_callbacks())
            assert adapter._connection._client is fake
            assert fake.logged_in
            assert fake.registered_events  # on_message handler registered
            assert adapter._connection._bot_user_id == BOT_USER_ID

            # Slash commands are published to the configured GUILD, never
            # globally: the adapter is single-guild by construction, guild
            # commands apply immediately, and a global registration is
            # per-application so it would leak into other bridges' guilds.
            assert len(fake.http.bulk_upserts) == 1
            application_id, guild_id, payload = fake.http.bulk_upserts[0]
            assert application_id == fake.application_id
            assert guild_id == GUILD_ID
            # A server without auto-route registers no `/auto-route`.
            assert {c["name"] for c in payload} == {
                c.name for c in commands_for({}) if not c.hidden and c.description
            } | {VIEW_ACTIVITY_COMMAND}

            await adapter.stop()
            assert fake.closed
            assert adapter._connection._client is None
            assert adapter._connection._tree is None

    _run(scenario())


def test_start_raises_when_gateway_connection_fails() -> None:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    every_sender_an_agent(adapter)
    adapter.set_feature_flags({})
    fake = _FakeGatewayClient()
    fake.connect_behavior = "raise"
    fake.connect_exc = RuntimeError("login failed")
    # ready never fires, so the failing connect task is what completes first.

    async def scenario() -> None:
        with patch.object(adapter_module.discord, "Client", lambda **kw: fake):
            with pytest.raises(RuntimeError, match="gateway connection failed") as exc:
                await adapter.start(*_noop_callbacks())
            assert isinstance(exc.value.__cause__, RuntimeError)
            assert str(exc.value.__cause__) == "login failed"

    _run(scenario())


def test_a_quiet_copy_logs_in_for_the_api_and_opens_no_socket() -> None:
    """Another process holds the bridge and listens for it. Discord delivers
    every event to every socket, so this copy opens none, and leaves the
    commands to the one that does."""
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    every_sender_an_agent(adapter)
    adapter.set_feature_flags({})
    adapter.set_listening(False)
    fake = _FakeGatewayClient()

    async def scenario() -> None:
        with patch.object(adapter_module.discord, "Client", lambda **kw: fake):
            await adapter.start(*_noop_callbacks())
            assert fake.logged_in
            assert adapter._connection._connect_task is None
            assert fake.registered_events == []
            assert fake.http.bulk_upserts == []
            assert adapter._require_client() is fake

            await adapter.stop()
            assert fake.closed

    _run(scenario())


def test_start_times_out_when_never_ready_and_stops() -> None:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    every_sender_an_agent(adapter)
    adapter.set_feature_flags({})
    fake = _FakeGatewayClient()  # hangs on connect, never becomes ready

    async def scenario() -> None:
        with (
            patch.object(adapter_module.discord, "Client", lambda **kw: fake),
            patch.object(connection_module, "_READY_TIMEOUT", 0.05),
        ):
            with pytest.raises(RuntimeError, match="not ready"):
                await adapter.start(*_noop_callbacks())
            # Timeout path tears the half-open client down.
            assert fake.closed
            assert adapter._connection._client is None

    _run(scenario())

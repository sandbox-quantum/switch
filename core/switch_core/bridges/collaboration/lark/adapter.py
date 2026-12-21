"""Lark (and Feishu) as a Switch messaging platform.

One custom app's bot speaks for every agent, with the agent's name at the top
of each message, the way Webex and Telegram do it. The bridge hears Lark over
the long connection Lark offers custom apps (`lark.socket`), not an event
address, so nothing has to reach Switch from the internet: no public URL, no
tunnel, no address to verify.

An agent's words go out as rich-text posts whose Markdown Lark renders, and a
turn's status and a request go out as cards, which Lark lets the bridge redraw
as often as they change, where a post allows twenty edits.

What Lark itself does not allow a bot, and so this does not do, is declared in
the class attributes below and listed on the docs page: in a group a bot hears
only the messages that mention it unless it was granted every message, it has
no typing indicator, and it can find people only by email address unless they
have spoken to it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, ClassVar

import httpx
from pydantic import Field, field_validator

from switch_core.bridges.agent.commands import COMMANDS_BY_NAME
from switch_core.bridges.collaboration.adapter import (
    ActivityMark,
    ActivityMarkRefused,
    AgentIdentity,
    MessagePartlySent,
    PlatformAdapter,
    PrivateNoticeRefused,
    RichContent,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.lark.cards import card, read_press
from switch_core.bridges.collaboration.lark.client import (
    Cloud,
    LarkApiError,
    LarkClient,
    LarkFileTooLarge,
)
from switch_core.bridges.collaboration.lark.socket import (
    Connector,
    LarkEventStream,
)
from switch_core.bridges.collaboration.lark.text import (
    MAX_POST_CHARS,
    ROOM_WIDE_MENTION,
    FileRef,
    card_mention,
    chunk,
    defuse_raw_mentions,
    for_card,
    post_content,
    read_message,
    render_mentions,
)
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    BridgeConnectionConfig,
    BridgeCredentialError,
    BridgeOperationError,
    ChannelRetirement,
    ChannelType,
    CreatedChannel,
    DirectoryUser,
    FailureReason,
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    InboundUserJoin,
    InboundUserLeave,
    PrivateNoticeDelivery,
    RetireOutcome,
)
from switch_core.bridges.collaboration.session.renderers import (
    Drawn,
    offered_controls,
    position_action,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    render_request,
    turn_status,
)
from switch_core.outbound import OutboundPolicy

logger = logging.getLogger(__name__)

# How much a card's text may spend. Lark measures its limit in bytes of the
# whole card; the renderers count characters, so this leaves room for text
# that is not ASCII and for the card around it.
_CARD_LIMIT = 3000

# What Lark carries in one message: an image of up to 10 MB, a file of up to
# 30 MB. A larger image goes as a file.
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_FILE_BYTES = 30 * 1024 * 1024
_IMAGE_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/tiff"}
)

# The reaction for each mark. Lark's own emoji: "on it", and "one second" for
# a prompt waiting its turn.
_ACTIVITY_EMOJI: dict[ActivityMark, str] = {
    "working": "OnIt",
    "queued": "OneSecond",
    "done": "DONE",
    "stopped": "CrossMark",
}

# Reading back what was missed after the socket dropped: everything since it
# dropped, with a margin for clocks. Switch writes a post, and a command, once
# however many times it is handed on (its row is keyed by the Lark message id),
# so a message read back that was already handled writes nothing.
_RECONNECT_MARGIN = timedelta(seconds=30)
_READ_BACK_MESSAGES = 50

# Bounded memory of what this process has seen, never needed for correctness:
# a restart that forgets it costs a lookup, not a duplicate.
_REMEMBERED = 2000

_COMMAND_PREFIXES = ("!", "/")
_MENTION_WORD = re.compile(r"(?<![\w@])@[\w.-]+")


class _Bounded(OrderedDict[str, Any]):
    def remember(self, key: str, value: Any) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > _REMEMBERED:
            self.popitem(last=False)


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _handle_from(user: dict[str, Any], fallback: str) -> str:
    """The name a person goes by in Switch.

    The local part of their address where Lark shows the bot one, which is
    what people already recognise as theirs; otherwise their name with its
    spaces taken out, so an agent can still write it as one `@name` and have
    Switch turn it back into a Lark mention.
    """
    for key in ("email", "enterprise_email"):
        address = user.get(key)
        if isinstance(address, str) and "@" in address:
            return address.split("@", 1)[0].lower()
    for key in ("en_name", "name"):
        name = user.get(key)
        if isinstance(name, str) and name.strip():
            return re.sub(r"\s+", "", name.strip())
    return fallback


@dataclass(frozen=True)
class _Message:
    """A message as both an event and the message API describe it."""

    id: str
    chat_id: str
    chat_type: str | None
    message_type: str
    content: object
    mentions: object
    root_id: str | None
    sender_id: str
    sender_is_app: bool

    @classmethod
    def from_event(cls, event: dict[str, Any]) -> _Message:
        message = _dict(event.get("message"))
        sender = _dict(event.get("sender"))
        ids = _dict(sender.get("sender_id"))
        return cls(
            id=str(message.get("message_id") or ""),
            chat_id=str(message.get("chat_id") or ""),
            chat_type=str(message.get("chat_type") or "") or None,
            message_type=str(message.get("message_type") or ""),
            content=message.get("content"),
            mentions=message.get("mentions"),
            root_id=str(message.get("root_id") or "") or None,
            sender_id=str(ids.get("open_id") or ids.get("app_id") or ""),
            sender_is_app=sender.get("sender_type") in ("app", "bot"),
        )

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> _Message:
        sender = _dict(item.get("sender"))
        return cls(
            id=str(item.get("message_id") or ""),
            chat_id=str(item.get("chat_id") or ""),
            chat_type=None,
            message_type=str(item.get("msg_type") or ""),
            content=_dict(item.get("body")).get("content"),
            mentions=item.get("mentions"),
            root_id=str(item.get("root_id") or "") or None,
            sender_id=str(sender.get("id") or ""),
            sender_is_app=sender.get("sender_type") in ("app", "bot"),
        )


class LarkConnectionConfig(BridgeConnectionConfig):
    app_id: str = Field(
        title="App ID",
        description=(
            "The custom app's App ID, under Credentials & Basic Info in the "
            "Lark (or Feishu) developer console. It starts with cli_."
        ),
    )
    app_secret: str = Field(
        title="App Secret",
        description=(
            "The custom app's App Secret, on the same page as its App ID. "
            "Switch signs in as the app with the two of them."
        ),
    )
    cloud: Cloud = Field(
        default="lark",
        title="Lark or Feishu",
        description=(
            "Where the app was created: lark for larksuite.com, feishu for "
            "feishu.cn. An app's ID and secret work only on its own one."
        ),
    )

    @field_validator("app_id")
    @classmethod
    def _app_id_shape(cls, value: str) -> str:
        app_id = value.strip()
        if not app_id:
            raise ValueError("Paste the app's App ID.")
        if not app_id.startswith("cli_") or any(ch.isspace() for ch in app_id):
            raise ValueError(
                "A Lark App ID starts with cli_ and has no spaces in it. Copy it "
                "from Credentials & Basic Info in the developer console."
            )
        return app_id

    @field_validator("app_secret")
    @classmethod
    def _app_secret_shape(cls, value: str) -> str:
        secret = value.strip()
        if not secret:
            raise ValueError("Paste the app's App Secret.")
        if any(ch.isspace() for ch in secret):
            raise ValueError(
                "A Lark App Secret has no spaces in it. Copy it again from "
                "Credentials & Basic Info in the developer console."
            )
        return secret


class LarkAdapter(PlatformAdapter):
    display_name: ClassVar[str] = "Lark"
    # Set once docs/messaging-platforms/lark.md is published on the docs site.
    docs_slug: ClassVar[str | None] = None

    #: The event socket opens only in the process that holds the bridge: Lark
    #: hands each event to one of an app's sockets at random.
    keeps_quiet_unless_listening: ClassVar[bool] = True

    #: A turn's status and a request are drawn as cards, redrawn in place.
    draws_session_activity: ClassVar[bool] = True

    #: An edit notifies nobody on Lark, so a problem somebody has to act on
    #: gets a message of its own rather than an edit they would never see.
    separate_attention_slot: ClassVar[bool] = True

    channel_mention: ClassVar[str | None] = ROOM_WIDE_MENTION

    #: A bot can put several reactions on a message and take its own off.
    supports_activity_reactions: ClassVar[bool] = True
    supports_queue_reaction: ClassVar[bool] = True

    #: A bot creates groups and adds people to them, and finds anyone by
    #: email address; by name only the people Switch has already seen.
    supports_channel_creation: ClassVar[bool] = True
    supports_directory_search: ClassVar[bool] = True
    directory_search_hint: ClassVar[str] = "Your email address"

    #: Lark links only http(s), so Console links are rewritten to https.
    renders_custom_url_schemes: ClassVar[bool] = False

    #: Deleting a room takes the bot out of the group; the group and its
    #: history stay with the people in it.
    channel_on_delete: ClassVar[ChannelRetirement] = "left"

    #: A bot can write to anyone in its availability range one to one, so a
    #: notice about what one person posted goes to them alone.
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "direct_message"

    def __init__(
        self,
        *,
        config: LarkConnectionConfig,
        http: httpx.AsyncClient | None = None,
        socket_connector: Connector | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=False
        )
        self._client = LarkClient(
            config.app_id, config.app_secret, config.cloud, self._http
        )
        self._socket_connector = socket_connector
        self._stream: LarkEventStream | None = None
        self._bot_id: str | None = None
        self._bot_handle = "lark-bot"
        self._bot_name = "Switch"
        # handle -> open id, for writing `@handle` as a real mention.
        self._mention_targets: dict[str, str] = {}
        # open id -> handle, for naming who said something.
        self._handles: _Bounded = _Bounded()
        self._chats: _Bounded = _Bounded()
        self._seen: _Bounded = _Bounded()
        self._drawn: _Bounded = _Bounded()
        self._handling: set[str] = set()
        self._known_channels: set[str] = set()
        # Whether Lark has been seen to deliver a group message that did not
        # mention the bot, which it does only for an app granted every
        # message: reading back then takes in what it would have delivered.
        self._hears_whole_groups = False
        self._side_tasks: set[asyncio.Task[None]] = set()

    # ── Credentials and failures ────────────────────────────────────────────

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        if isinstance(exc, LarkApiError):
            if exc.unauthorized:
                return "auth_failed"
            if exc.status == 0 or exc.missing_scope:
                return "config_invalid"
            return "platform_error"
        return None

    @classmethod
    def claimed_workspace(cls, connection_config: dict[str, object]) -> str | None:
        """The app: Lark hands each of its events to one of its sockets at
        random, so two connections on one app would each miss some."""
        app_id = str(connection_config.get("app_id") or "").strip()
        return f"Lark app {app_id}" if app_id else None

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        config = LarkConnectionConfig.model_validate(connection_config)
        async with httpx.AsyncClient(timeout=15.0) as http:
            bot = await cls._identify(
                LarkClient(config.app_id, config.app_secret, config.cloud, http)
            )
        logger.info("Lark app's bot is %s", bot.get("app_name"))

    @staticmethod
    async def _identify(client: LarkClient) -> dict[str, Any]:
        """The app's bot, or the reason the app cannot be used."""
        try:
            return await client.bot_info()
        except LarkApiError as exc:
            if exc.unauthorized:
                raise BridgeCredentialError(
                    "Lark did not accept that App ID and App Secret. Copy both "
                    "again from Credentials & Basic Info, and check the app was "
                    "made on the cloud chosen here (Lark or Feishu)."
                ) from exc
            raise BridgeCredentialError(
                f"Could not check the app with Lark: {exc}"
            ) from exc

    # ── Lifecycle ───────────────────────────────────────────────────────────

    async def start(
        self,
        on_message: Callable[[InboundMessage], Awaitable[None]],
        on_command: Callable[[InboundCommand], Awaitable[None]],
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]],
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]],
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]],
    ) -> None:
        self._on_message = on_message
        self._on_command = on_command
        self._on_agent_joined = on_agent_joined
        self._on_user_joined = on_user_joined
        self._on_app_joined = on_app_joined
        bot = await self._identify(self._client)
        self._bot_id = str(bot["open_id"])
        self._bot_name = str(bot.get("app_name") or self._bot_name)
        self._bot_handle = _handle_from({"name": self._bot_name}, self._bot_handle)
        if not self._listening:
            logger.info("Lark bridge is quiet here; another process holds its socket")
            return
        extra: dict[str, Any] = {}
        if self._socket_connector is not None:
            extra["connector"] = self._socket_connector
        self._stream = LarkEventStream(
            self._client,
            on_event=self._on_event,
            on_connected=self._on_socket_open,
            **extra,
        )
        self._stream.start()

    async def stop(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            await stream.stop()
        for task in list(self._side_tasks):
            task.cancel()
        if self._owns_http:
            await self._http.aclose()

    async def ensure_channel_subscriptions(
        self, channels: list[tuple[str, str]]
    ) -> None:
        """Note the chats Switch knows, for reading back after the socket drops."""
        self._known_channels.update(channel_id for channel_id, _ in channels)

    # ── Reading back (`SupportsReadBack`) ───────────────────────────────────

    def listening(self) -> bool:
        """Whether Lark's events reach this adapter: once its socket is open."""
        return self._stream is not None and self._stream.connected

    async def read_back(self, since: datetime, channel_ids: Collection[str]) -> int:
        """Hand on, in order, what was posted in these chats after `since`.

        In a group, only what Lark would have delivered live: the messages
        that mention the bot, or every message once Lark has been seen to
        deliver those (`_hears_whole_groups`). What was handed on already is
        handed on again rather than skipped: it may be a live message waiting
        for this read-back, and a message handed on twice is written once.
        """
        handed = 0
        for chat_id in channel_ids:
            try:
                items = await self._client.messages_since(
                    chat_id, int(since.timestamp()), limit=_READ_BACK_MESSAGES
                )
            except LarkApiError as exc:
                logger.warning("Could not read back Lark chat %s: %s", chat_id, exc)
                continue
            for item in items:
                message = _Message.from_api(item)
                if not message.id or message.sender_id in (
                    self._bot_id,
                    self._client.app_id,
                ):
                    continue
                try:
                    if await self._relay(message, read_back=True):
                        handed += 1
                except Exception:
                    logger.exception(
                        "Could not hand on Lark message %s read back from chat %s",
                        message.id,
                        chat_id,
                    )
        if handed:
            logger.info("Read back %d Lark message(s)", handed)
        return handed

    async def _on_socket_open(self, down_since: datetime | None) -> None:
        """Read back what was said while the socket was down."""
        if down_since is None or not self._known_channels:
            return
        await self.read_back(down_since - _RECONNECT_MARGIN, set(self._known_channels))

    # ── Inbound ─────────────────────────────────────────────────────────────

    async def _on_event(self, envelope: dict[str, Any]) -> None:
        header = _dict(envelope.get("header"))
        event_type = header.get("event_type")
        event = _dict(envelope.get("event"))
        if event_type == "im.message.receive_v1":
            await self._handle_message(_Message.from_event(event))
        elif event_type == "card.action.trigger":
            await self._handle_press(event)
        elif event_type == "im.chat.member.bot.added_v1":
            await self._handle_bot_added(event)
        elif event_type == "im.chat.member.user.added_v1":
            await self._handle_users_added(event)
        elif event_type in (
            "im.chat.member.user.deleted_v1",
            "im.chat.member.user.withdrawn_v1",
        ):
            await self._handle_users_left(event)
        elif event_type == "im.message.recalled_v1":
            chat_id = str(event.get("chat_id") or "")
            message_id = str(event.get("message_id") or "")
            if chat_id and message_id:
                await self.report_message_deleted(chat_id, message_id)
        elif event_type == "im.chat.disbanded_v1":
            chat_id = str(event.get("chat_id") or "")
            if chat_id:
                await self.report_channel_removed(chat_id, deleted=True)
        else:
            logger.debug("Ignoring Lark event %s", event_type)

    async def _handle_message(self, message: _Message) -> bool:
        """Hand one live message to Switch. False when it was not handed on."""
        if (
            not message.id
            or not message.chat_id
            or message.id in self._seen
            or message.id in self._handling
        ):
            return False
        # Remembered only once handed on: one that fails is read back again
        # rather than lost.
        self._handling.add(message.id)
        try:
            handed = await self._relay(message, read_back=False)
        finally:
            self._handling.discard(message.id)
        self._seen.remember(message.id, True)
        return handed

    async def _relay(self, message: _Message, *, read_back: bool) -> bool:
        if message.sender_id and message.sender_id in (
            self._bot_id,
            self._client.app_id,
        ):
            return False
        handles: dict[str, str] = {}
        for mention in message.mentions if isinstance(message.mentions, list) else []:
            ids = _dict(mention).get("id")
            open_id = ids.get("open_id") if isinstance(ids, dict) else ids
            if isinstance(open_id, str) and open_id and open_id != self._bot_id:
                handles[open_id] = await self._handle(open_id)
        inbound = read_message(
            message.message_type,
            message.content,
            message.mentions,
            self._bot_id,
            handles,
        )
        channel_type = await self._channel_type(message.chat_id, message.chat_type)
        in_group = channel_type != "direct"
        if in_group and not inbound.mentions_bot:
            if read_back and not self._hears_whole_groups:
                return False
            if not read_back:
                self._hears_whole_groups = True
        text = inbound.text
        sender_name = (
            await self._handle(message.sender_id) if message.sender_id else "lark-user"
        )
        channel_name = await self._chat_name(message.chat_id)

        command = self._command_in(text)
        if command is not None and self._on_command is not None:
            parts = text.split(None, 1)
            await self._on_command(
                InboundCommand(
                    channel_id=message.chat_id,
                    channel_type=channel_type,
                    sender_id=message.sender_id,
                    sender_name=sender_name,
                    command=command,
                    args=parts[1].strip() if len(parts) > 1 else "",
                    message_ref=message.id,
                    root_id=message.root_id,
                    channel_name=channel_name,
                )
            )
            return True

        if self._on_message is None:
            return False
        attachments, failures = await self._files(message.id, inbound.files)
        if not text and not attachments and not failures:
            return False
        # The bot's mention is how a group message reaches the bot at all, so
        # it counts as addressing an agent only when the message names none:
        # `@Switch fix it` in a room with one agent is for that agent, and
        # `@Switch @coder fix it` is for coder without anything being guessed.
        addressed_to_bot = (inbound.mentions_bot or not in_group) and (
            _MENTION_WORD.search(text) is None
        )
        await self._on_message(
            InboundMessage(
                channel_id=message.chat_id,
                channel_type=channel_type,
                sender_id=message.sender_id,
                sender_name=sender_name,
                content=text,
                message_ref=message.id,
                root_id=message.root_id,
                channel_name=channel_name,
                attachments=attachments,
                attachment_failures=failures,
                self_mention_token=self._bot_handle if addressed_to_bot else None,
                sender_is_app=message.sender_is_app,
            )
        )
        return True

    @staticmethod
    def _command_in(text: str) -> str | None:
        """The command a message runs, or None for ordinary text.

        `!` is Switch's own and means nothing else, so an unknown `!name` is a
        misspelt command and is answered as one. `/` opens paths and dates as
        often as commands, so only a name Switch knows makes it one.
        """
        if not text or text[0] not in _COMMAND_PREFIXES:
            return None
        first = text.split(None, 1)[0]
        name = first[1:].lower()
        if not name:
            return None
        if name in COMMANDS_BY_NAME or first.startswith("!"):
            return name
        return None

    async def _files(
        self, message_id: str, files: list[FileRef]
    ) -> tuple[list[Attachment], list[AttachmentFailure]]:
        attachments: list[Attachment] = []
        failures: list[AttachmentFailure] = []
        for file in files:
            try:
                filename, mimetype, data = await self._client.download(
                    message_id,
                    file.key,
                    file.kind,
                    max_bytes=self._max_attachment_bytes,
                )
            except LarkFileTooLarge as exc:
                failures.append(
                    AttachmentFailure(
                        filename=file.name or exc.filename, reason=str(exc)
                    )
                )
                continue
            except (LarkApiError, httpx.HTTPError) as exc:
                logger.warning("Could not download a Lark file: %s", exc)
                failures.append(
                    AttachmentFailure(
                        filename=file.name or file.kind,
                        reason="Lark would not hand it over",
                    )
                )
                continue
            attachments.append(
                Attachment(filename=file.name or filename, mimetype=mimetype, data=data)
            )
        return attachments, failures

    async def _handle_press(self, event: dict[str, Any]) -> None:
        action = _dict(event.get("action"))
        press = read_press(action.get("value"))
        if press is None:
            logger.info("Ignoring a press on a Lark card that is not a Switch card")
            return
        if self._on_interaction is None:
            logger.warning(
                "A press on a Switch card has nowhere to go: this bridge handles "
                "no interactions, so the card should not have had buttons"
            )
            return
        operator = _dict(event.get("operator"))
        context = _dict(event.get("context"))
        open_id = str(operator.get("open_id") or "")
        if not open_id or open_id == self._bot_id:
            return
        token, position = press
        handle = await self._handle(open_id)
        await self._on_interaction(
            InboundInteraction(
                channel_id=str(context.get("open_chat_id") or ""),
                sender_id=open_id,
                sender_name=handle,
                sender_display_name=await self._name(open_id) or handle,
                action_id=position_action(position),
                value=token,
                message_ref=str(context.get("open_message_id") or "") or None,
            )
        )

    async def _handle_bot_added(self, event: dict[str, Any]) -> None:
        chat_id = str(event.get("chat_id") or "")
        if not chat_id or self._on_app_joined is None:
            return
        operator = _dict(event.get("operator_id"))
        await self._on_app_joined(
            InboundAppJoin(
                channel_id=chat_id,
                channel_type=await self._channel_type(chat_id, None),
                channel_name=str(event.get("name") or "")
                or await self._chat_name(chat_id),
                added_by_external_user_id=str(operator.get("open_id") or "") or None,
            )
        )

    async def _handle_users_added(self, event: dict[str, Any]) -> None:
        chat_id = str(event.get("chat_id") or "")
        if not chat_id or self._on_user_joined is None:
            return
        channel_type = await self._channel_type(chat_id, None)
        channel_name = str(event.get("name") or "") or await self._chat_name(chat_id)
        for user in event.get("users") or []:
            open_id = str(_dict(_dict(user).get("user_id")).get("open_id") or "")
            if not open_id:
                continue
            await self._on_user_joined(
                InboundUserJoin(
                    channel_id=chat_id,
                    channel_type=channel_type,
                    external_user_id=open_id,
                    external_username=await self._handle(
                        open_id, str(_dict(user).get("name") or "") or None
                    ),
                    channel_name=channel_name,
                )
            )

    async def _handle_users_left(self, event: dict[str, Any]) -> None:
        chat_id = str(event.get("chat_id") or "")
        if not chat_id:
            return
        for user in event.get("users") or []:
            open_id = str(_dict(_dict(user).get("user_id")).get("open_id") or "")
            if open_id:
                await self._user_left(
                    InboundUserLeave(
                        channel_id=chat_id,
                        external_user_id=open_id,
                        external_username=self._handles.get(open_id),
                    )
                )

    async def _handle(self, open_id: str, name: str | None = None) -> str:
        """What a person is called in Switch, learned once and remembered.

        Read from Lark's directory, which needs the app granted to read it;
        without that, the name Lark showed with the event, and failing that
        the open id itself.
        """
        known = self._handles.get(open_id)
        if known:
            return str(known)
        try:
            user = await self._client.user(open_id)
        except LarkApiError as exc:
            logger.info("Could not read Lark person %s: %s", open_id, exc)
            user = {}
        if name and not user:
            user = {"name": name}
        handle = _handle_from(user, open_id)
        claimed = self._mention_targets.get(handle)
        if claimed is not None and claimed != open_id:
            # Two people share a local part or a name; the open id is theirs
            # alone.
            handle = open_id
        # Remembered either way, so a person Lark will not describe costs one
        # lookup rather than one a message; only a real handle is mentionable.
        self._handles.remember(open_id, handle)
        if handle != open_id:
            self._mention_targets.setdefault(handle, open_id)
        return handle

    async def _name(self, open_id: str | None) -> str | None:
        """Who someone is, by the name Lark shows for them."""
        if not open_id:
            return None
        try:
            user = await self._client.user(open_id)
        except LarkApiError as exc:
            logger.info("Could not read Lark person %s: %s", open_id, exc)
            return None
        return str(user.get("name") or user.get("en_name") or "") or None

    def is_placeholder_username(self, username: str) -> bool:
        return username.startswith("ou_")

    async def _chat(self, chat_id: str) -> dict[str, Any]:
        cached = self._chats.get(chat_id)
        if cached is not None:
            return dict(cached)
        chat = await self._client.chat(chat_id)
        self._chats.remember(chat_id, chat)
        return chat

    async def _chat_name(self, chat_id: str) -> str | None:
        try:
            chat = await self._chat(chat_id)
        except LarkApiError as exc:
            logger.info("Could not read Lark chat %s: %s", chat_id, exc)
            return None
        return str(chat.get("name") or "") or None

    async def _channel_type(self, chat_id: str, hint: str | None) -> ChannelType:
        """The chat's type, taken as private where Lark will not say."""
        if hint == "p2p":
            return "direct"
        try:
            return self._type_of(await self._chat(chat_id))
        except LarkApiError as exc:
            logger.info("Could not read Lark chat %s: %s", chat_id, exc)
            return "channel_private"

    @staticmethod
    def _type_of(chat: dict[str, Any]) -> ChannelType:
        """Direct for a one-to-one chat, and a group by whether anyone in the
        organisation may find and join it."""
        if chat.get("chat_mode") == "p2p":
            return "direct"
        if chat.get("chat_type") == "public":
            return "channel_public"
        return "channel_private"

    # ── Text ────────────────────────────────────────────────────────────────

    def translate_inbound(self, raw_message: str) -> str:
        """Already Switch Markdown: `text.read_message` did the reading."""
        return raw_message

    def _render_outbound(self, content: str) -> str:
        return render_mentions(defuse_raw_mentions(content), self._mention_targets)

    def prime_mention_targets(self, targets: dict[str, str]) -> None:
        for handle, open_id in targets.items():
            self._mention_targets[handle] = open_id
            self._handles.remember(open_id, handle)

    def render_app_mention(self, token: str) -> str:
        return f"**@{self._bot_name}**"

    def _bridge_display_name(self) -> str:
        return self._bot_name

    # ── Outbound ────────────────────────────────────────────────────────────

    async def _label(self, sender_name: str) -> str:
        agent = await self.agent_rendering(sender_name)
        return f"**{agent.body_label}**"

    async def _post_one(
        self,
        channel_id: str,
        msg_type: str,
        content: dict[str, Any],
        thread_root_id: str | None,
        *,
        wait_out_throttle: bool = True,
    ) -> dict[str, Any]:
        if thread_root_id:
            return await self._client.reply(
                thread_root_id, msg_type, content, wait_out_throttle=wait_out_throttle
            )
        return await self._client.send(
            "chat_id",
            channel_id,
            msg_type,
            content,
            wait_out_throttle=wait_out_throttle,
        )

    async def _post(
        self, channel_id: str, parts: list[str], thread_root_id: str | None
    ) -> str | None:
        """Post `parts` in order; the first one's id is the message's.

        A refusal of the first part is raised, when nothing has been posted. A
        later part refused ends the run: the parts already posted stand, the
        chat is told the rest is missing, and `MessagePartlySent` is raised.
        """
        first: str | None = None
        for index, part in enumerate(parts):
            try:
                sent = await self._post_one(
                    channel_id, "post", post_content(part), thread_root_id
                )
            except LarkApiError as exc:
                if first is None:
                    raise
                logger.warning(
                    "Only %d of %d parts of a message reached Lark chat %s: %s",
                    index,
                    len(parts),
                    channel_id,
                    exc,
                )
                await self._note_truncation(
                    channel_id, thread_root_id, index, len(parts)
                )
                raise MessagePartlySent(
                    platform="Lark",
                    first_ref=first,
                    delivered=index,
                    total=len(parts),
                ) from exc
            first = first or str(sent.get("message_id") or "") or None
        return first

    async def _note_truncation(
        self, channel_id: str, thread_root_id: str | None, delivered: int, total: int
    ) -> None:
        notice = (
            f"_Only {delivered} of {total} parts of this message could be "
            "delivered; Lark refused the rest._"
        )
        try:
            await self._post_one(
                channel_id, "post", post_content(notice), thread_root_id
            )
        except LarkApiError as exc:
            logger.error(
                "Could not tell Lark chat %s that a message is cut short; "
                "nothing there says so: %s",
                channel_id,
                exc,
            )

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        label = await self._label(sender_name)
        try:
            return await self._post(
                channel_id, chunk(f"{label}\n{content}"), thread_root_id
            )
        except LarkApiError as exc:
            logger.warning("Lark refused a message in chat %s: %s", channel_id, exc)
            return None

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
        drawn: str | None = None,
    ) -> str | None:
        body = self._admin_body(self.translate_outbound(content), drawn)
        try:
            return await self._post(channel_id, chunk(body), thread_root_id)
        except LarkApiError as exc:
            logger.warning("Lark refused a notice in chat %s: %s", channel_id, exc)
            return None

    async def send_attachment(
        self,
        channel_id: str,
        sender_name: str,
        filename: str,
        mimetype: str,
        data: bytes,
        caption: str | None = None,
        thread_root_id: str | None = None,
    ) -> str | None:
        """The agent's name and caption as a post, then the file under it.

        A Lark message carries one file and no text, so the two go as two
        messages; the file's is the one returned.
        """
        as_image = mimetype in _IMAGE_TYPES and len(data) <= _MAX_IMAGE_BYTES
        if not data or (not as_image and len(data) > _MAX_FILE_BYTES):
            return await super().send_attachment(
                channel_id,
                sender_name,
                filename,
                mimetype,
                data,
                caption,
                thread_root_id,
            )
        label = await self._label(sender_name)
        text = f"{label}\n{self.translate_outbound(caption)}" if caption else label
        try:
            if as_image:
                key = await self._client.upload_image(filename, mimetype, data)
                msg_type, content = "image", {"image_key": key}
            else:
                key = await self._client.upload_file(filename, mimetype, data)
                msg_type, content = "file", {"file_key": key}
        except LarkApiError as exc:
            logger.warning("Lark would not take file %s: %s", filename, exc)
            return await super().send_attachment(
                channel_id,
                sender_name,
                filename,
                mimetype,
                data,
                caption,
                thread_root_id,
            )
        try:
            await self._post(channel_id, chunk(text), thread_root_id)
        except (LarkApiError, MessagePartlySent) as exc:
            logger.warning(
                "Lark refused the caption of file %s in chat %s: %s",
                filename,
                channel_id,
                exc,
            )
        try:
            sent = await self._post_one(channel_id, msg_type, content, thread_root_id)
        except LarkApiError as exc:
            logger.warning("Lark refused a file in chat %s: %s", channel_id, exc)
            return None
        return str(sent.get("message_id") or "") or None

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        markdown = new_content
        if len(markdown) > MAX_POST_CHARS:
            # An edit changes one message; the parts a long post was split
            # into are not tracked, so the edit is cut, visibly, to fit.
            logger.warning(
                "Edit to Lark message %s is longer than one message allows; "
                "cutting it short",
                message_ref,
            )
            note = "\n\n_(cut short: too long for one edited Lark message)_"
            markdown = chunk(new_content, MAX_POST_CHARS - len(note))[0] + note
        try:
            await self._client.edit(message_ref, "post", post_content(markdown))
        except LarkApiError as exc:
            logger.warning("Lark refused an edit to %s: %s", message_ref, exc)

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        try:
            await self._client.delete(message_ref)
        except LarkApiError as exc:
            if not exc.gone:
                logger.warning("Lark refused to recall %s: %s", message_ref, exc)

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        """A Lark bot has no typing indicator to show."""

    async def mark_activity(
        self,
        channel_id: str,
        message_ref: str,
        *,
        agent_name: str,
        mark: ActivityMark,
        on: bool,
        force: bool = False,
    ) -> None:
        """One reaction per mark through the one bot, whichever agent it is for.

        The bot's own reactions of that kind are read first, so adding a mark
        already there, or removing one that is not, leaves the message as
        asked — which a restart's reconciliation (`force`) relies on.
        """
        emoji = _ACTIVITY_EMOJI[mark]
        try:
            mine = await self._client.own_reactions(message_ref, emoji)
            if on and not mine:
                await self._client.add_reaction(message_ref, emoji)
            elif not on:
                for reaction_id in mine:
                    await self._client.remove_reaction(message_ref, reaction_id)
        except LarkApiError as exc:
            if exc.gone:
                return
            raise ActivityMarkRefused(
                f"Lark refused to {'add' if on else 'remove'} the {mark} reaction "
                f"on {message_ref}: {exc}"
            ) from exc

    # ── Private notices ─────────────────────────────────────────────────────

    async def _direct(self, open_id: str, markdown: str) -> None:
        for part in chunk(markdown):
            await self._client.send("open_id", open_id, "post", post_content(part))

    async def notify_privately(
        self,
        *,
        channel_id: str,
        channel_name: str | None,
        user_id: str,
        content: str,
        thread_root_id: str | None,
    ) -> None:
        where = channel_name or await self._chat_name(channel_id)
        heading = (
            f"About your message in **{self.escape_label_for_body(where)}**:\n"
            if where
            else ""
        )
        try:
            await self._direct(user_id, heading + self.translate_outbound(content))
        except LarkApiError as exc:
            if exc.status == 400:
                raise PrivateNoticeRefused(str(exc)) from exc
            raise

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """Tell one person, one to one with the bot, that an answer missed.

        Only they need to know, and Lark lets a bot write to anyone in its
        availability range directly. Falls back to saying it beside the card
        if the direct message fails.
        """
        where = await self._chat_name(channel_id)
        place = f" in **{self.escape_label_for_body(where)}**" if where else ""
        try:
            await self._direct(
                actor_ref,
                f"Your answer{place} did not go through: "
                f"{self.escape_label_for_body(text)}",
            )
        except Exception as exc:
            logger.info(
                "Could not tell %s directly (%s); saying it in the chat",
                actor_ref,
                exc,
            )
            await super().tell_actor(
                channel_id, actor_ref, actor_name, thread_ref, text
            )

    # ── Rich content ────────────────────────────────────────────────────────

    def rich_fallback_limit(self) -> int:
        return _CARD_LIMIT

    def rich_fallback_text(self, content: RichContent) -> str:
        return self._draw(content, mention=None).text

    def _draw(
        self,
        content: RichContent,
        *,
        mention: str | None,
        responder: str | None = None,
    ) -> Drawn:
        escape = self._rich_escape
        limit = self.rich_fallback_limit()
        markup = self.rich_markup()
        tail = f"\n{self.unnotified_notice()}" if content.notify_unreachable else ""
        if isinstance(content, TurnActivity):
            text = turn_status(
                content.items,
                content.turn,
                escape=escape,
                limit=max(1, limit - len(tail)),
                markup=markup,
                elapsed_seconds=content.elapsed_seconds,
                mention=mention,
                error_summary=content.error_summary,
                tool_detail=True,
            )
            return Drawn(text=f"{text}{tail}", answerable=False)
        drawn = render_request(
            content.request,
            content.reference,
            escape=escape,
            limit=max(1, limit - len(tail)),
            markup=markup,
            responder=responder,
            unavailable_reason=content.unavailable_reason,
            control_label_limit=None,
            tick_menu=False,
        )
        return replace(drawn, text=f"{drawn.text}{tail}")

    async def _card(
        self, agent_name: str, content: RichContent, *, notify: bool
    ) -> tuple[dict[str, Any], str]:
        """The card a publication is, and its text for a failure to carry.

        A mention in a card notifies the person named, so the one a turn or a
        request is for goes in the card itself.
        """
        agent = await self.agent_rendering(agent_name)
        who = content.notify_external_id if notify else None
        if isinstance(content, TurnActivity):
            drawn = self._draw(content, mention=card_mention(who) if who else None)
            body = for_card(drawn.text)
            return card(agent, body, None, []), body
        responder = (
            card_mention(content.responder_external_id)
            if content.responder_external_id
            else None
        )
        drawn = self._draw(content, mention=None, responder=responder)
        body = for_card(drawn.text)
        if who:
            body = f"{card_mention(who)}\n{body}"
        controls = (
            offered_controls(content.request)
            if drawn.answerable and self._on_interaction is not None
            else []
        )
        return card(agent, body, content.reference.token, controls), body

    @staticmethod
    def _rich_failure(exc: LarkApiError, what: str, text: str) -> Exception:
        if exc.throttled:
            return RichContentThrottled(retry_after=1.0, text=text)
        if exc.status >= 500:
            # Lark may have taken it: not a refusal, so the caller keeps its
            # reservation rather than posting a second copy.
            return exc
        return RichContentFailed(f"{what}: {exc}", text=text)

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        body, text = await self._card(agent_name, content, notify=True)
        try:
            sent = await self._post_one(
                channel_id,
                "interactive",
                body,
                thread_root_id,
                wait_out_throttle=False,
            )
        except LarkApiError as exc:
            raise self._rich_failure(
                exc, f"Lark refused the card in chat {channel_id}", text
            ) from exc
        ref = str(sent.get("message_id") or "")
        if not ref:
            raise RichContentFailed(
                f"Lark returned no id for the card in chat {channel_id}", text=text
            )
        self._drawn.remember(ref, body)
        return ref

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        """Redraw a card in place. A redraw that would show what is already
        there sends nothing."""
        body, text = await self._card(
            agent_name, replace(content, notify_external_id=None), notify=False
        )
        if self._drawn.get(message_ref) == body:
            return
        try:
            await self._client.update_card(message_ref, body, wait_out_throttle=False)
        except LarkApiError as exc:
            raise self._rich_failure(
                exc, f"Lark refused the redraw of {message_ref}", text
            ) from exc
        self._drawn.remember(message_ref, body)

    # ── Chats and people ────────────────────────────────────────────────────

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        title = name.strip()[:60] or "Switch"
        try:
            chat = await self._client.create_chat(
                title, topic.strip()[:100], public=channel_type == "channel_public"
            )
        except LarkApiError as exc:
            raise BridgeOperationError(
                f"Lark would not create the group: {exc}"
            ) from exc
        chat_id = str(chat.get("chat_id") or "")
        if not chat_id:
            raise BridgeOperationError("Lark created a group but returned no id for it")
        self._chats.remember(chat_id, chat)
        return CreatedChannel(id=chat_id, name=str(chat.get("name") or title))

    async def create_dm_channel(
        self, *, agent_name: str, user_name: str, user_external_id: str
    ) -> str:
        """The one-to-one chat between the bot and a person, opened by writing
        to them: Lark makes it the first time a bot writes to someone."""
        agent = await self.agent_rendering(agent_name)
        try:
            sent = await self._client.send(
                "open_id",
                user_external_id,
                "post",
                post_content(
                    f"**{agent.body_label}** from Switch will talk with you here."
                ),
            )
        except LarkApiError as exc:
            raise BridgeOperationError(
                f"Lark would not open a one-to-one chat: {exc}"
            ) from exc
        chat_id = str(sent.get("chat_id") or "")
        if not chat_id:
            raise BridgeOperationError(
                "Lark returned no chat for the one-to-one message"
            )
        return chat_id

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        try:
            return self._type_of(await self._chat(channel_id))
        except LarkApiError as exc:
            raise BridgeOperationError(f"Could not read the Lark chat: {exc}") from exc

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        """Agents post through the one bot, which is already in the group."""

    async def add_users_to_channel(
        self, channel_id: str, user_names: list[str], user_external_ids: list[str]
    ) -> list[str]:
        if not user_external_ids:
            return []
        try:
            return await self._client.add_members(channel_id, list(user_external_ids))
        except LarkApiError as exc:
            logger.warning("Could not add people to Lark chat %s: %s", channel_id, exc)
            return list(user_external_ids)

    async def create_agent_identity(self, agent: AgentIdentity) -> None:
        """One bot speaks for every agent; the agent's name is in each message."""

    async def remove_agent_identity(self, agent: AgentIdentity) -> None:
        """Nothing on Lark belongs to one agent."""

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        return []

    async def retire_channel(self, external_channel_id: str) -> RetireOutcome:
        """Take the bot out of the group, leaving it with the people in it."""
        try:
            await self._client.leave_chat(external_channel_id)
        except LarkApiError as exc:
            if exc.gone or exc.not_in_chat:
                return RetireOutcome(outcome="left")
            return RetireOutcome.failed(f"Lark would not let the bot leave: {exc}")
        return RetireOutcome(outcome="left")

    async def search_directory_users(self, query: str) -> list[DirectoryUser]:
        """People by email address, and by name among those Switch has seen.

        Lark lets an app look a person up by address but not search its
        directory by name, so a name finds only people who have already
        spoken where the bot could hear them.
        """
        query = query.strip().lstrip("@")
        if not query:
            return []
        found: dict[str, str | None] = {}
        try:
            if "@" in query:
                for email, open_id in (
                    await self._client.open_ids_by_email([query.lower()])
                ).items():
                    found[open_id] = email
            else:
                folded = query.casefold()
                for handle, open_id in self._mention_targets.items():
                    if folded in handle.casefold():
                        found.setdefault(open_id, None)
        except LarkApiError as exc:
            raise RuntimeError(f"Lark directory search failed: {exc}") from exc
        users: list[DirectoryUser] = []
        for open_id, address in found.items():
            try:
                user = await self._client.user(open_id)
            except LarkApiError as exc:
                logger.info("Could not read Lark person %s: %s", open_id, exc)
                user = {}
            users.append(
                DirectoryUser(
                    external_user_id=open_id,
                    username=await self._handle(open_id),
                    display_name=str(user.get("name") or ""),
                    email=address or user.get("email") or None,
                )
            )
        return users

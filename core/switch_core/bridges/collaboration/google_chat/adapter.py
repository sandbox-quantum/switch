from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, ClassVar, cast

import httpx
from pydantic import Field, field_validator

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_display_name import ZERO_WIDTH_SPACE
from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    MessagePartlySent,
    PlatformAdapter,
    PlatformRefused,
    PlatformThrottled,
    RefusalKind,
    RequestCard,
    RichContent,
    RichContentFailed,
    TurnActivity,
)
from switch_core.bridges.collaboration.google_chat.auth import (
    GoogleAuthManager,
    validate_token_uri,
)
from switch_core.bridges.collaboration.google_chat.cards import (
    render_request_card,
    render_turn_activity_card,
)
from switch_core.bridges.collaboration.google_chat.client import (
    GoogleChatClient,
    GoogleChatRefused,
)
from switch_core.bridges.collaboration.google_chat.consumer import (
    InboundConsumer,
    channel_type_of_space,
)
from switch_core.bridges.collaboration.google_chat.formatting import (
    markdown_to_google_chat,
    split_message_chunks,
    thread_of_message,
)
from switch_core.bridges.collaboration.google_chat.subscriptions import (
    WorkspaceEventsManager,
)
from switch_core.bridges.collaboration.models import (
    BridgeConnectionConfig,
    BridgeCredentialError,
    BridgeOperationError,
    ChannelCreationUnsupported,
    ChannelRetirement,
    ChannelType,
    CreatedChannel,
    FailureReason,
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
    InboundMessage,
    InboundUserJoin,
    OutboundAttachment,
    RetireOutcome,
    readable_size,
)
from switch_core.outbound import OutboundPolicy, guarded_async_client

logger = logging.getLogger(__name__)

# The opening of a Google Chat mention, `<users/ID>` for one person and
# `<users/all>` for everyone in the space, which Google Chat resolves from the
# text alone. Switch writes neither, so one in a body came from somewhere else.
_RAW_MENTION = re.compile(r"<(?=users/)", re.IGNORECASE)


class GoogleChatConnectionConfig(BridgeConnectionConfig):
    """Connection configuration for Google Chat collaboration bridge."""

    service_account_json: str = Field(
        ...,
        description="GCP Service Account JSON key string with pubsub.subscriber and chat.bot permissions.",
        json_schema_extra={"format": "password"},
    )
    project_id: str = Field(
        ...,
        description="Google Cloud Project ID.",
    )
    subscription_id: str = Field(
        ...,
        description="Cloud Pub/Sub pull subscription receiving Chat App interaction events and Workspace Events.",
    )
    topic_id: str | None = Field(
        default=None,
        description="Optional Cloud Pub/Sub topic name for Google Workspace Events subscriptions.",
    )
    user_client_id: str | None = Field(
        default=None,
        description="Optional OAuth2 client ID for Workspace Events space subscriptions.",
    )
    user_client_secret: str | None = Field(
        default=None,
        description="Optional OAuth2 client secret for Workspace Events space subscriptions.",
        json_schema_extra={"format": "password"},
    )
    user_refresh_token: str | None = Field(
        default=None,
        description="Optional OAuth2 refresh token for Workspace Events space subscriptions.",
        json_schema_extra={"format": "password"},
    )
    slash_command_map: dict[str, str] | None = Field(
        default=None,
        description="Optional mapping from numeric Google Chat slash command IDs to Switch command names.",
    )

    @field_validator("service_account_json")
    @classmethod
    def validate_service_account_json(cls, v: str) -> str:
        try:
            data = json.loads(v)
        except Exception as exc:
            raise ValueError(f"service_account_json is not valid JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise ValueError("service_account_json must be a JSON object.")
        if data.get("type") != "service_account":
            raise ValueError("service_account_json 'type' must be 'service_account'.")
        if not data.get("client_email"):
            raise ValueError("service_account_json missing required 'client_email'.")
        if not data.get("private_key"):
            raise ValueError("service_account_json missing required 'private_key'.")
        if "token_uri" in data:
            try:
                validate_token_uri(data["token_uri"])
            except BridgeCredentialError as exc:
                raise ValueError(
                    f"service_account_json 'token_uri' is invalid: {exc}"
                ) from exc
        return v

    @property
    def service_account_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.service_account_json))


class GoogleChatAdapter(PlatformAdapter):
    """Collaboration bridge adapter for Google Chat via Cloud Pub/Sub and Workspace Events."""

    display_name: ClassVar[str] = "Google Chat"
    docs_slug: ClassVar[str | None] = "google-chat"
    receives_webhooks: ClassVar[bool] = False
    keeps_quiet_unless_listening: ClassVar[bool] = True
    draws_session_activity: ClassVar[bool] = True
    supports_channel_creation: ClassVar[bool] = False
    supports_directory_search: ClassVar[bool] = False
    renders_custom_url_schemes: ClassVar[bool] = False
    relays_files: ClassVar[bool] = False
    supports_activity_reactions: ClassVar[bool] = False
    channel_on_delete: ClassVar[ChannelRetirement] = "left"

    def __init__(self, config: GoogleChatConnectionConfig) -> None:
        super().__init__()
        self.config = config

        self.auth_manager = GoogleAuthManager(
            config.service_account_dict,
            user_client_id=config.user_client_id,
            user_client_secret=config.user_client_secret,
            user_refresh_token=config.user_refresh_token,
        )
        self.client = GoogleChatClient(self.auth_manager)
        self.workspace_events_mgr = WorkspaceEventsManager(
            self.client,
            config.topic_id,
            has_user_oauth=self.auth_manager.has_user_oauth,
        )
        self.consumer = InboundConsumer(
            config.project_id,
            config.subscription_id,
            self.client,
            self.workspace_events_mgr,
            slash_command_map=config.slash_command_map,
            max_attachment_bytes=self._max_attachment_bytes,
        )
        self._channel_types: dict[str, ChannelType] = {}
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._tenant_id: str | None = None
        self._bridge_id: str | None = None

    def set_outbound_policy(self, policy: OutboundPolicy) -> None:
        super().set_outbound_policy(policy)
        self.auth_manager.set_outbound_policy(policy)
        self.client.set_outbound_policy(policy)

    def set_session_factory(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        self._session_factory = session_factory
        self.consumer.session_factory = session_factory

    def set_tenant_id(self, tenant_id: str) -> None:
        self._tenant_id = tenant_id
        self.consumer.tenant_id = tenant_id

    def set_bridge_id(self, bridge_id: str) -> None:
        self._bridge_id = bridge_id
        self.consumer.bridge_id = bridge_id

    async def ensure_channel_subscriptions(
        self, channels: list[tuple[str, str]]
    ) -> None:
        """(Re)establish Workspace Events subscriptions for the given channels on startup."""
        if not self._listening:
            return
        for channel_id, _channel_type in channels:
            space_name = self.client._normalize_space_name(channel_id)
            await self.workspace_events_mgr.ensure_space_subscription(space_name)

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        """Verify Service Account parsing, token minting, Pub/Sub subscription access, and Chat API reachability."""
        config = GoogleChatConnectionConfig.model_validate(connection_config)
        auth = GoogleAuthManager(
            config.service_account_dict,
            user_client_id=config.user_client_id,
            user_client_secret=config.user_client_secret,
            user_refresh_token=config.user_refresh_token,
        )
        auth.set_outbound_policy(outbound_policy)
        auth.validate_service_account_structure()

        async with guarded_async_client(outbound_policy, timeout=30.0) as http_client:
            client = GoogleChatClient(auth, http_client=http_client)
            # 1. Verify token minting
            await auth.get_service_account_token()

            # 2. Verify Pub/Sub subscription accessibility
            await client.get_subscription(config.project_id, config.subscription_id)

            # 3. Verify Google Chat API reachable
            try:
                await client.list_spaces()
            except BridgeCredentialError:
                raise
            except Exception as exc:
                raise BridgeCredentialError(
                    f"Google Chat API check failed. Verify Chat API is enabled in project {config.project_id}: {exc}"
                ) from exc

    @classmethod
    def exclusive_resource(cls, connection_config: dict[str, object]) -> str | None:
        """One bridge per Pub/Sub subscription: two pulling the same one would
        each get some of its events and neither all of them."""
        project = str(connection_config.get("project_id") or "")
        subscription = str(connection_config.get("subscription_id") or "")
        if not subscription:
            return None
        if "/" not in subscription:
            subscription = f"projects/{project}/subscriptions/{subscription}"
        return f"Google Cloud Pub/Sub subscription {subscription}"

    @classmethod
    def classify_refusal(cls, exc: BaseException) -> RefusalKind:
        """A rate limit or a failure on Google's side clears; an app not in
        the space may be added in a moment; any other refusal of a request is
        refused again."""
        refused = exc if isinstance(exc, GoogleChatRefused) else exc.__cause__
        if not isinstance(refused, GoogleChatRefused):
            return "transient"
        if refused.status == 429 or refused.status >= 500:
            return "transient"
        if refused.status in (403, 404):
            return "bounded"
        return "permanent"

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        if isinstance(exc, BridgeCredentialError):
            return "auth_failed"
        if isinstance(exc, GoogleChatRefused) and exc.status == 403:
            return "auth_failed"
        if isinstance(exc, GoogleChatRefused) and exc.status == 404:
            return "config_invalid"
        if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
            return "network"
        if isinstance(exc, BridgeOperationError):
            return "platform_error"
        return None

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

        self.consumer.max_attachment_bytes = self._max_attachment_bytes
        self.consumer.set_callbacks(
            on_message=on_message,
            on_command=on_command,
            on_agent_joined=on_agent_joined,
            on_user_joined=on_user_joined,
            on_app_joined=on_app_joined,
            on_interaction=self._on_interaction,
        )

        # Multi-pod lease safety: Only pull and renew when holding lease!
        if self._listening:
            logger.info(
                "Lease-holding pod starting Google Chat Pub/Sub consumer and Workspace Events renewal."
            )
            self.consumer.start()
            self.workspace_events_mgr.start()
        else:
            logger.info(
                "Quiet pod running Google Chat adapter in API-only mode without listeners."
            )

    async def stop(self) -> None:
        logger.info("Stopping Google Chat adapter.")
        await self.consumer.stop()
        await self.workspace_events_mgr.stop()
        await self.client.aclose()

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        body_text = content
        if sender_name:
            label = (await self.agent_rendering(sender_name)).body_label
            body_text = f"*{label}*: {content}"

        formatted = self._render_outbound(body_text)
        chunks = split_message_chunks(formatted)
        first_ref: str | None = None
        thread_root_id = await self._thread_for(thread_root_id)

        for index, chunk in enumerate(chunks):
            try:
                res = await self.client.create_message(
                    space_id=channel_id,
                    text=chunk,
                    thread_name=thread_root_id,
                )
            except (BridgeOperationError, httpx.HTTPError) as exc:
                if first_ref is None:
                    raise self._post_refusal(exc) from exc
                await self._note_truncation(
                    channel_id, thread_root_id, index, len(chunks), exc
                )
                raise MessagePartlySent(
                    platform="Google Chat",
                    first_ref=first_ref,
                    delivered=index,
                    total=len(chunks),
                ) from exc
            msg_name = res.get("name")
            if first_ref is None and msg_name:
                first_ref = msg_name

        return first_ref

    def _post_refusal(self, error: Exception) -> Exception:
        """The exception a refusal of a whole post is raised as.

        `PlatformRefused` where Google Chat said no for good, so the bridge
        says so in the room; `PlatformThrottled` where it is still answering
        429 after the waits inside one send, so the message is posted later;
        the error itself for anything else, such as an answer that never came.
        """
        if not isinstance(error, GoogleChatRefused):
            return error
        if error.status == 429:
            return PlatformThrottled(str(error), retry_after=error.retry_after or 30.0)
        if error.status in (403, 404):
            return PlatformRefused(
                str(error),
                reason=(
                    "Google Chat says the Switch app can't post in this space. "
                    "It may have been removed from it, or the space may be gone."
                ),
                channel_reachable=False,
            )
        if 400 <= error.status < 500:
            return PlatformRefused(
                str(error),
                reason="Google Chat wouldn't accept it as written.",
                channel_reachable=True,
            )
        return error

    # ── Files an agent sends ─────────────────────────────────────────────────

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
        return await self._send_files_notice(
            channel_id,
            sender_name,
            [(filename, len(data))],
            caption=caption,
            thread_root_id=thread_root_id,
        )

    async def send_attachments(
        self,
        channel_id: str,
        sender_name: str,
        files: list[OutboundAttachment],
        caption: str | None = None,
        thread_root_id: str | None = None,
    ) -> str | None:
        return await self._send_files_notice(
            channel_id,
            sender_name,
            [(file.filename, len(file.data)) for file in files],
            caption=caption,
            thread_root_id=thread_root_id,
        )

    async def send_unrelayed_attachment(
        self,
        channel_id: str,
        sender_name: str,
        filename: str,
        size: int | None,
        *,
        caption: str | None,
        thread_root_id: str | None,
    ) -> str | None:
        return await self._send_files_notice(
            channel_id,
            sender_name,
            [(filename, size)],
            caption=caption,
            thread_root_id=thread_root_id,
        )

    async def _send_files_notice(
        self,
        channel_id: str,
        sender_name: str,
        files: list[tuple[str, int | None]],
        *,
        caption: str | None,
        thread_root_id: str | None,
    ) -> str | None:
        """One post, as the agent, for every file of one send, saying Google
        Chat did not get them (`relays_files`): the caption, then a line naming
        each file with its size (`None` where nothing says how big it is).

        Google Chat takes an upload only from a signed-in person, never from
        an app, so the files stay in the Switch room.
        """
        escape = self.escape_label_for_body
        named = [
            escape(name) if size is None else f"{escape(name)} ({readable_size(size)})"
            for name, size in files
        ]
        if len(named) == 1:
            line = (
                f"📎 {named[0]} wasn't sent to {self.display_name}. It's in the "
                "Switch room."
            )
        else:
            line = (
                f"📎 {len(named)} files weren't sent to {self.display_name}: "
                f"{', '.join(named)}. They're in the Switch room."
            )
        body = f"{caption}\n\n{line}" if caption else line
        return await self.send_message(
            channel_id, sender_name, self.translate_outbound(body), thread_root_id
        )

    # ── What a space lets Switch hear ────────────────────────────────────────

    async def _is_direct(self, channel_id: str) -> bool:
        known = self._channel_types.get(channel_id)
        if known is None:
            try:
                known = await self.get_channel_type(channel_id)
            except (BridgeOperationError, httpx.HTTPError):
                return False
        return known == "direct"

    async def sees_only_replies_and_commands(self, channel_id: str) -> bool:
        """Chat hands an app only the messages that mention it, its commands
        and presses on its cards. A space is read in full through a Workspace
        Events subscription, so one without it, because the connection was set
        up without one or Google refused it, hears no more than that. A direct
        chat with the app delivers everything."""
        space = self.client._normalize_space_name(channel_id)
        if self.workspace_events_mgr.reads_whole_space(space):
            return False
        return not await self._is_direct(channel_id)

    async def agent_greeting(
        self, channel_id: str, agent_name: str, greeting: str
    ) -> str:
        if not await self.sees_only_replies_and_commands(channel_id):
            return greeting
        return (
            f"Hi! I'm {agent_name}. Switch only sees messages here that mention "
            f"the Switch app, so mention the Switch app and @{agent_name} "
            "together when you need me."
        )

    def replies_and_commands_hint(self) -> str:
        return (
            "Switch only sees messages here that mention the Switch app. To add "
            "an agent, mention the Switch app and type `!invite-agent "
            "@agent-name`; once an agent is in the room, mention the Switch app "
            "together with the agent's @name to talk to it."
        )

    async def attention(self) -> str | None:
        failures = self.workspace_events_mgr.failures
        if not failures:
            return None
        count = len(failures)
        spaces = "1 space" if count == 1 else f"{count} spaces"
        return (
            f"Google would not let Switch read every message in {spaces}, so "
            "agents there only see messages that mention the Switch app. Check "
            "that the Google Workspace Events API is on, that the account behind "
            "the refresh token is a member of each space, and that the Pub/Sub "
            f"topic lets Google publish to it. Google said: {next(iter(failures.values()))}"
        )

    async def _thread_for(self, thread_root_id: str | None) -> str | None:
        """The Chat thread to post in for a reply under `thread_root_id`.

        Core names a thread by its root message, the ref that message was
        relayed or sent under, and Chat wants the thread's own name. The name
        is read off the message's; when it cannot be, the message is asked
        which thread it is in. A thread name is passed through. None, which
        posts at the top of the space, when neither says.
        """
        if thread_root_id is None or "/threads/" in thread_root_id:
            return thread_root_id
        thread = thread_of_message(thread_root_id)
        if thread is not None:
            return thread
        try:
            message = await self.client.get_message(thread_root_id)
        except (BridgeOperationError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not find the Google Chat thread of %s, so the reply to it "
                "is posted at the top of the space: %s",
                thread_root_id,
                exc,
            )
            return None
        return message.get("thread", {}).get("name") or None

    async def _note_truncation(
        self,
        channel_id: str,
        thread_root_id: str | None,
        delivered: int,
        total: int,
        refusal: Exception,
    ) -> None:
        """Say in the space that a split message stopped part way, after the
        parts that arrived."""
        logger.error(
            "Only %d of %d parts of a message reached Google Chat space %s: %s",
            delivered,
            total,
            channel_id,
            refusal,
        )
        try:
            await self.client.create_message(
                space_id=channel_id,
                text=(
                    f"_Only {delivered} of {total} parts of this message could be "
                    "delivered; Google Chat refused the rest._"
                ),
                thread_name=thread_root_id,
            )
        except (BridgeOperationError, httpx.HTTPError) as exc:
            logger.error(
                "Could not tell Google Chat space %s that a message is cut short; "
                "nothing there says so: %s",
                channel_id,
                exc,
            )

    async def update_message(
        self,
        channel_id: str,
        message_ref: str,
        new_content: str,
    ) -> None:
        formatted = self._render_outbound(new_content)
        await self.client.patch_message(
            message_name=message_ref,
            text=formatted,
            update_mask="text",
        )

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        await self.client.delete_message(message_ref)

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        # Google Chat REST API does not support bot typing indicators; no-op
        pass

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        card: dict[str, Any]
        if isinstance(content, TurnActivity):
            card = render_turn_activity_card(
                content, (await self.agent_rendering(agent_name)).field_label
            )
        elif isinstance(content, RequestCard):
            card = render_request_card(
                content, (await self.agent_rendering(agent_name)).field_label
            )
        else:
            raise ValueError(f"Unknown RichContent type: {type(content)}")

        try:
            res = await self.client.create_message(
                space_id=channel_id,
                cards_v2=[card],
                thread_name=await self._thread_for(thread_root_id),
            )
            msg_ref = res.get("name")
            if not msg_ref:
                raise RichContentFailed(
                    f"Google Chat create_message returned no message name in space {channel_id}",
                    text=self.rich_fallback_text(content),
                )
            return str(msg_ref)
        except Exception as exc:
            raise RichContentFailed(
                f"Google Chat refused rich post in space {channel_id}: {exc}",
                text=self.rich_fallback_text(content),
            ) from exc

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        card: dict[str, Any]
        if isinstance(content, TurnActivity):
            card = render_turn_activity_card(
                content, (await self.agent_rendering(agent_name)).field_label
            )
        elif isinstance(content, RequestCard):
            card = render_request_card(
                content, (await self.agent_rendering(agent_name)).field_label
            )
        else:
            raise ValueError(f"Unknown RichContent type: {type(content)}")

        try:
            await self.client.patch_message(
                message_name=message_ref,
                cards_v2=[card],
                update_mask="cards_v2",
            )
        except Exception as exc:
            raise RichContentFailed(
                f"Google Chat refused rich update for {message_ref}: {exc}",
                text=self.rich_fallback_text(content),
            ) from exc

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        raise ChannelCreationUnsupported(
            "Google Chat app-authenticated bot cannot create spaces directly."
        )

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        space = await self.client.get_space(channel_id)
        channel_type = channel_type_of_space(space) or "channel_public"
        self._channel_types[channel_id] = channel_type
        return channel_type

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        pass

    async def add_users_to_channel(
        self,
        channel_id: str,
        user_names: list[str],
        user_external_ids: list[str],
    ) -> list[str]:
        return []

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        return []

    async def create_agent_identity(self, identity: AgentIdentity) -> None:
        pass

    async def remove_agent_identity(self, identity: AgentIdentity) -> None:
        pass

    async def retire_channel(self, channel_id: str) -> RetireOutcome:
        try:
            await self.client.leave_space(channel_id)
            return RetireOutcome(outcome="left")
        except Exception as exc:
            return RetireOutcome.failed(f"Failed to leave Google Chat space: {exc}")

    def translate_inbound(self, text: str) -> str:
        return text

    def _render_outbound(self, text: str) -> str:
        """Markdown as Google Chat formatting, with any mention already in it
        shown as written: a zero-width space after its `<` leaves it legible
        and unresolved, so text an agent echoed cannot notify a person, or the
        whole space with `<users/all>`."""
        return _RAW_MENTION.sub("<" + ZERO_WIDTH_SPACE, markdown_to_google_chat(text))

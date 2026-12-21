from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

import httpx
from pydantic import ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_display_name import ZERO_WIDTH_SPACE
from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    MessagePartlySent,
    PlatformAdapter,
    PlatformRefused,
    PlatformThrottled,
    PrivateNoticeRefused,
    RefusalKind,
    RemovalFailed,
    RequestCard,
    RichContent,
    RichContentFailed,
    RichContentThrottled,
    ThreadUnavailable,
    TurnActivity,
)
from switch_core.bridges.collaboration.google_chat.auth import (
    SPACE_MANAGEMENT_SCOPES,
    GoogleAuthManager,
    validate_token_uri,
)
from switch_core.bridges.collaboration.google_chat.cards import (
    render_files_card,
    render_prompt_buttons,
    render_request_card,
    render_turn_activity_card,
)
from switch_core.bridges.collaboration.google_chat.client import (
    GoogleChatClient,
    GoogleChatRefused,
)
from switch_core.bridges.collaboration.google_chat.consumer import (
    UNSAID_SPACE_TYPE,
    InboundConsumer,
    channel_type_of_space,
)
from switch_core.bridges.collaboration.google_chat.formatting import (
    ThreadsSeen,
    message_chunks,
    space_of_message,
)
from switch_core.bridges.collaboration.google_chat.subscriptions import (
    WorkspaceEventsManager,
)
from switch_core.bridges.collaboration.models import (
    BridgeConnectionConfig,
    BridgeCredentialError,
    BridgeErrorKind,
    BridgeOperationError,
    ChannelCreationUnsupported,
    ChannelRetirement,
    ChannelType,
    CreatedChannel,
    DirectMessageUnavailable,
    DirectoryUser,
    DirectPrompt,
    FailureReason,
    InboundAgentJoin,
    InboundAppJoin,
    InboundCommand,
    InboundMessage,
    InboundUserJoin,
    OutboundAttachment,
    PrivateNoticeDelivery,
    RetireOutcome,
    error_kind_for_status,
    readable_size,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.room_store import RoomStore
from switch_core.deeplinks import ConsoleLink
from switch_core.outbound import OutboundPolicy, guarded_async_client

logger = logging.getLogger(__name__)

# The opening of a Google Chat mention, `<users/ID>` for one person and
# `<users/all>` for everyone in the space, which Google Chat resolves from the
# text alone. Switch writes neither, so one in a body came from somewhere else.
# Markdown that is a block rather than running text: a heading, a list item,
# a table row, a quote, a code fence.
_STARTS_WITH_BLOCK = re.compile(r"\s*(#{1,6}\s|[-*+]\s|\d+[.)]\s|\||>|```|~~~)")
_RAW_MENTION = re.compile(r"<(?=users/)", re.IGNORECASE)
# A person's Chat resource name, `users/123`, which is an id and not a name.
_USER_RESOURCE_NAME = re.compile(r"^users/[^/\s]+$")
# One `id=command` pair of a slash command map typed as text.
_COMMAND_PAIR = re.compile(r"^\s*([^\s=:]+)\s*[=:]\s*/?([^\s=:]+)\s*$")
_COMMAND_MAP_FORMAT = (
    "slash_command_map pairs each Google Chat command ID with the Switch "
    "command it runs, like `1=invite-agent, 2=help`."
)

_PROMPT_NO_DIRECT_CHAT = (
    "Switch can message you on Google Chat only once you have a chat with the "
    "Switch app. To get the message there, open a chat with the Switch app in "
    "Google Chat and send it anything, then ask again, or use the code instead."
)


# What Google answers a project whose Chat API is on and whose Chat app was
# never configured, lowercased.
_NO_CHAT_APP = "chat app not found"

_NEEDS_SIGN_IN = (
    "This Google Chat connection needs the optional sign-in step before "
    "Switch can create spaces or add people to them: Google lets only a "
    "person do either. Fill in user_client_id, user_client_secret and "
    "user_refresh_token, from a sign-in granted "
    + ", ".join(scope.rsplit("/", 1)[-1] for scope in SPACE_MANAGEMENT_SCOPES.split())
    + ". Until then, create the space in Google Chat and add the Switch app "
    "to it; Switch adopts it as a room."
)
# How many names are tried for a new space when Google says a name is taken.
_SPACE_NAME_ATTEMPTS = 5

# How long a throttled card waits when Google Chat names no wait of its own.
_DEFAULT_THROTTLE_WAIT_SECONDS = 30.0
# People in connected spaces, as an account search finds them: how long one
# reading of the spaces' members is kept, and the most spaces and people one
# reading takes in, so a search costs a bounded number of calls.
DIRECTORY_TTL_SECONDS = 300.0
DIRECTORY_MAX_SPACES = 100
DIRECTORY_MAX_PEOPLE = 5000
# The least time between a write to a space and a card's redraw there: Google
# documents about one write a second for each space.
SPACE_WRITE_SPACING_SECONDS = 1.0


# The shared Google Chat app's one Pub/Sub pull, as owned work
# (`ownership.py`): the kind, and its one key. A bridge on the shared app is
# held beside it (`GoogleChatAdapter.held_with`).
GOOGLE_CHAT_APP = "google-chat-app"
GOOGLE_CHAT_APP_KEY = "app"


@dataclass(frozen=True)
class GoogleChatSharedConnection:
    """What the shared Google Chat app hands each bridge it serves.

    The shared app is the one Chat app Switch registered with Google and
    published, which every organisation that installed it shares. Its service
    account signs in for all of them, so the sign-in is held once, by the
    deployment, and a bridge on it holds no credential of its own.
    """

    #: The shared app's service account sign-in. One object for every bridge,
    #: so the deployment asks Google for one token and not one per bridge.
    auth_manager: GoogleAuthManager
    #: The shared app's Pub/Sub topic, as `projects/P/topics/T`, which the
    #: Workspace Events subscriptions of every organisation deliver to. None
    #: when the deployment names no topic.
    topic_path: str | None


class GoogleChatConnectionConfig(BridgeConnectionConfig):
    """Connection configuration for Google Chat collaboration bridge."""

    # The three are required on the registration form, which only ever creates
    # a bridge on a Chat app its workspace registered. The model allows them
    # absent because a bridge on the shared app holds none; the validator
    # below decides.
    model_config = ConfigDict(
        json_schema_extra={
            "required": ["service_account_json", "project_id", "subscription_id"]
        }
    )

    service_account_json: str | None = Field(
        default=None,
        description="GCP Service Account JSON key string with pubsub.subscriber and chat.bot permissions.",
        json_schema_extra={"format": "password"},
    )
    project_id: str | None = Field(
        default=None,
        description="Google Cloud Project ID.",
    )
    subscription_id: str | None = Field(
        default=None,
        description="Cloud Pub/Sub pull subscription receiving Chat App interaction events and Workspace Events.",
    )
    #: How this bridge's events reach it, which is decided by which Chat app
    #: the connection came from and not by an operator's preference.
    #:
    #: `own_subscription` is a Chat app the workspace registered for itself:
    #: the bridge signs in with the service account above and pulls that
    #: app's Pub/Sub subscription. `shared` is the Chat app Switch published:
    #: the bridge holds no credential and pulls nothing, and the deployment's
    #: shared app hands it the events of its organisation.
    #:
    #: Hidden from the registration form: reaching the form means the
    #: workspace's own app, and `shared` is written by the install flow.
    event_delivery: SkipJsonSchema[Literal["own_subscription", "shared"]] = (
        "own_subscription"
    )
    #: The Google Workspace organisation a bridge on the shared app serves, as
    #: Google's customer id (`C03g7vnki`). Written by the install flow, and
    #: what decides which organisation's events this bridge is handed.
    customer_id: SkipJsonSchema[str | None] = None
    topic_id: str | None = Field(
        default=None,
        description="Optional Cloud Pub/Sub topic for Google Workspace Events subscriptions: its name, or its full `projects/…/topics/…` path.",
    )
    user_client_id: str | None = Field(
        default=None,
        description="Optional OAuth2 client ID of the person Switch acts as: to read every message in a space, and to create spaces and add people to them.",
    )
    user_client_secret: str | None = Field(
        default=None,
        description="Optional OAuth2 client secret for that sign-in.",
        json_schema_extra={"format": "password"},
    )
    user_refresh_token: str | None = Field(
        default=None,
        description="Optional OAuth2 refresh token for that sign-in, granted the scopes the setup guide lists.",
        json_schema_extra={"format": "password"},
    )
    slash_command_map: dict[str, str] | None = Field(
        default=None,
        description=(
            "Optional. Only for slash commands registered in Google Chat under a "
            "name other than the Switch command's: each command ID and the Switch "
            "command it runs, written as `1=invite-agent, 2=help`."
        ),
    )

    @field_validator("slash_command_map", mode="before")
    @classmethod
    def read_slash_command_map(cls, v: object) -> object:
        """Take the map as text too: a connection form has one text box per
        field, so it arrives as `1=invite-agent, 2=help` or as a JSON object
        in a string. An empty box is no map."""
        if isinstance(v, str):
            typed = v.strip()
            if not typed:
                return None
            if typed.startswith(("{", "[")):
                try:
                    v = json.loads(typed)
                except ValueError as exc:
                    raise ValueError(_COMMAND_MAP_FORMAT) from exc
            else:
                pairs = [
                    _COMMAND_PAIR.match(pair)
                    for pair in re.split(r"[,\n]", typed)
                    if pair.strip()
                ]
                if not all(pairs):
                    raise ValueError(_COMMAND_MAP_FORMAT)
                v = {pair.group(1): pair.group(2) for pair in pairs if pair}
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError(_COMMAND_MAP_FORMAT)
        return {str(key): str(name).lstrip("/") for key, name in v.items()}

    @field_validator("service_account_json")
    @classmethod
    def validate_service_account_json(cls, v: str | None) -> str | None:
        if v is None:
            return None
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

    @model_validator(mode="after")
    def _credentials_match_delivery(self) -> GoogleChatConnectionConfig:
        """Refuse the half-states that look configured and cannot work.

        A bridge with its own subscription and no service account, project or
        subscription signs in to nothing and pulls nothing, so it would
        receive no event. A bridge on the shared app that carries any of the
        workspace's own settings is the opposite mistake: a credential for an
        app this bridge is not on, read as evidence that it is. And one that
        names no organisation would be handed no organisation's events.
        """
        own = {
            "service_account_json": self.service_account_json,
            "project_id": self.project_id,
            "subscription_id": self.subscription_id,
        }
        if self.event_delivery == "own_subscription":
            missing = [name for name, value in own.items() if not value]
            if missing:
                raise ValueError(
                    f"{', '.join(missing)} required: without them Switch cannot "
                    "sign in to the Chat app or pull its events."
                )
            return self
        held = [name for name, value in own.items() if value]
        held += [
            name
            for name in (
                "topic_id",
                "user_client_id",
                "user_client_secret",
                "user_refresh_token",
            )
            if getattr(self, name)
        ]
        if held:
            raise ValueError(
                f"{', '.join(held)} must be empty for a bridge on the shared "
                "Google Chat app: its credentials are the deployment's, not "
                "this connection's."
            )
        if not self.customer_id:
            raise ValueError(
                "customer_id is required for a bridge on the shared Google "
                "Chat app: it names the organisation whose events this bridge "
                "is handed."
            )
        return self

    @property
    def shared(self) -> bool:
        """Whether this bridge is on the shared Google Chat app."""
        return self.event_delivery == "shared"

    @property
    def topic_path(self) -> str | None:
        """The topic as Workspace Events wants it named,
        `projects/P/topics/T`, whether the field holds that or only `T`."""
        if not self.topic_id or "/" in self.topic_id:
            return self.topic_id
        return f"projects/{self.project_id}/topics/{self.topic_id}"

    @property
    def service_account_dict(self) -> dict[str, Any]:
        """The bridge's own service account key. Empty for a bridge on the
        shared app, which holds none."""
        if self.service_account_json is None:
            return {}
        return cast(dict[str, Any], json.loads(self.service_account_json))


class GoogleChatAdapter(PlatformAdapter):
    """Collaboration bridge adapter for Google Chat via Cloud Pub/Sub and Workspace Events."""

    display_name: ClassVar[str] = "Google Chat"
    # No page of its own on the docs site yet, so Console links the index.
    docs_slug: ClassVar[str | None] = None
    receives_webhooks: ClassVar[bool] = False
    keeps_quiet_unless_listening: ClassVar[bool] = True
    draws_session_activity: ClassVar[bool] = True
    #: A running turn's card counts its seconds, so it reads as working and
    #: not as stuck. One edit every five seconds a turn, where Google allows
    #: a space about one write a second between every card and every answer.
    redraws_for_elapsed_time: ClassVar[bool] = True
    clock_redraw_seconds: ClassVar[float] = 5.0
    #: A finished turn's card is deleted: the answer is in the space, and the
    #: card would only sit beside it. One that failed or was stopped stays,
    #: saying what did not happen. An app cannot react on Google Chat, so
    #: nothing is left on the asking message in its place.
    removes_finished_status: ClassVar[bool] = True
    keeps_stopped_status: ClassVar[bool] = True
    #: Only as a person: a connection that holds someone's sign-in creates
    #: spaces as them (`channel_creation_blocker` says when it holds none).
    supports_channel_creation: ClassVar[bool] = True
    #: An app cannot search the organization's directory, so the search
    #: covers the people in the spaces this app is in, by the name Chat shows.
    supports_directory_search: ClassVar[bool] = True
    directory_search_hint: ClassVar[str] = "Your name"
    renders_custom_url_schemes: ClassVar[bool] = False
    relays_files: ClassVar[bool] = False
    supports_activity_reactions: ClassVar[bool] = False
    channel_on_delete: ClassVar[ChannelRetirement] = "left"
    #: A message carrying `privateMessageViewer` is shown in the space to that
    #: one person and the app.
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "ephemeral"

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
            config.topic_path,
            has_user_oauth=self.auth_manager.has_user_oauth,
        )
        # What kind of space each one is, as learned from Google and from the
        # events that say. Shared with the consumer, which learns most of them.
        self._channel_types: dict[str, ChannelType] = {}
        # Which thread each message sits in, as messages in and out have said.
        self._threads = ThreadsSeen()
        self.consumer = InboundConsumer(
            config.project_id,
            config.subscription_id,
            self.client,
            self.workspace_events_mgr,
            slash_command_map=config.slash_command_map,
            max_attachment_bytes=self._max_attachment_bytes,
            channel_types=self._channel_types,
            threads=self._threads,
        )
        # Whether a bridge on the shared app has been handed the app's sign-in
        # (`attach_shared_app`). Until then its own sign-in above is empty and
        # every call to Google would be refused, so `start` refuses first.
        self._shared_attached = False
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._tenant_id: str | None = None
        self._bridge_id: str | None = None
        # Until when, on the monotonic clock, no card is redrawn for its
        # clock alone, after Google Chat answered a redraw with a rate limit.
        self._redraws_held_until = 0.0
        self._room_store = RoomStore()
        # The people in this app's spaces, by `users/…` name, and when that
        # reading goes stale on the monotonic clock.
        self._directory: dict[str, str] = {}
        self._directory_stale_at = 0.0
        self._directory_lock = asyncio.Lock()

    def set_outbound_policy(self, policy: OutboundPolicy) -> None:
        super().set_outbound_policy(policy)
        # The shared app's sign-in is the deployment's, which gave it the
        # policy when it was built.
        if not self._shared_attached:
            self.auth_manager.set_outbound_policy(policy)
        self.client.set_outbound_policy(policy)

    @property
    def serves_shared_app(self) -> bool:
        """Whether this bridge is on the shared Google Chat app."""
        return self.config.shared

    def attach_shared_app(self, connection: GoogleChatSharedConnection) -> None:
        """Hand a bridge on the shared Google Chat app the app's sign-in and
        topic, which it holds none of.

        Called by the shared app as the bridge starts, before anything in it
        runs, and again when the shared app hands it an event, as a backstop.
        Only the first call does anything. A bridge on a Chat app its own
        workspace registered already has its own and is left alone.
        """
        if not self.serves_shared_app or self._shared_attached:
            return
        self._shared_attached = True
        self.auth_manager = connection.auth_manager
        self.client.auth_manager = connection.auth_manager
        self.workspace_events_mgr.set_topic(connection.topic_path)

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
        if config.shared:
            # A bridge on the shared app holds no credential of its own. The
            # deployment's is checked when the shared app starts pulling.
            return
        # Guaranteed by the config's validator for a bridge with its own app.
        assert config.project_id is not None
        assert config.subscription_id is not None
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
                if _NO_CHAT_APP in str(exc).lower():
                    raise BridgeCredentialError(
                        f"Project {config.project_id} has no Google Chat app "
                        "yet. In the Google Cloud console, open the Google Chat "
                        "API's Configuration page, fill it in and save it, then "
                        f"check again. Google said: {exc}"
                    ) from exc
                raise BridgeCredentialError(
                    f"Google Chat API check failed. Verify Chat API is enabled in project {config.project_id}: {exc}"
                ) from exc

    @classmethod
    def exclusive_resource(cls, connection_config: dict[str, object]) -> str | None:
        """One bridge per Pub/Sub subscription: two pulling the same one would
        each get some of its events and neither all of them. And one bridge
        per organisation on the shared app, whose events go to one bridge."""
        if connection_config.get("event_delivery") == "shared":
            customer = str(connection_config.get("customer_id") or "")
            if not customer:
                return None
            return f"Google Workspace organisation {customer} on the shared Google Chat app"
        project = str(connection_config.get("project_id") or "")
        subscription = str(connection_config.get("subscription_id") or "")
        if not subscription:
            return None
        if "/" not in subscription:
            subscription = f"projects/{project}/subscriptions/{subscription}"
        return f"Google Cloud Pub/Sub subscription {subscription}"

    @classmethod
    def held_with(cls, connection_config: dict[str, object]) -> tuple[str, str] | None:
        """A bridge on the shared app is handed its events in-process by the
        shared app's one Pub/Sub pull, so it is held in the process that
        pulls."""
        if connection_config.get("event_delivery") == "shared":
            return (GOOGLE_CHAT_APP, GOOGLE_CHAT_APP_KEY)
        return None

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
    def classify_error(cls, exc: BaseException) -> BridgeErrorKind | None:
        """A call Google answered with an error carries the status it
        answered with."""
        if isinstance(exc, GoogleChatRefused):
            return error_kind_for_status(exc.status)
        return None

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
            on_user_left=self._user_left,
            on_message_edited=self.report_message_edited,
            on_message_deleted=self.report_message_deleted,
            on_space_deleted=self._space_deleted,
            on_tell=self.tell_actor,
        )

        if self.serves_shared_app and not self._shared_attached:
            raise BridgeOperationError(
                "This Google Chat connection is on the shared Google Chat app, "
                "which this deployment has not configured, so it has nothing "
                "to sign in with."
            )

        # Multi-pod lease safety: Only pull and renew when holding lease!
        if self._listening:
            logger.info(
                "Lease-holding pod starting Google Chat Pub/Sub consumer and Workspace Events renewal."
            )
            # A bridge on the shared app pulls nothing: the shared app pulls
            # for every organisation and hands this bridge its own events.
            if not self.serves_shared_app:
                self.consumer.start()
            self.workspace_events_mgr.start()
        else:
            logger.info(
                "Quiet pod running Google Chat adapter in API-only mode without listeners."
            )

    async def _space_deleted(self, channel_id: str) -> None:
        await self.report_channel_removed(channel_id, deleted=True)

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
        return await self._post_text(
            channel_id, sender_name, content, thread_root_id, cards_v2=None
        )

    async def _post_text(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None,
        *,
        cards_v2: list[dict[str, Any]] | None,
    ) -> str | None:
        """Post words as an agent, split where they are too long for one
        message, with `cards_v2` under the last part. Returns the first
        part's name."""
        # `content` arrives rendered: every caller runs `translate_outbound`.
        body_text = content
        if sender_name:
            label = (await self.agent_rendering(sender_name)).body_label
            # A heading, list, table, quote or code block only reads as one
            # at the start of a line, so the name gets a line to itself.
            gap = "\n\n" if _STARTS_WITH_BLOCK.match(content) else " "
            body_text = f"**{label}**:{gap}{content}"

        chunks = message_chunks(_defuse_raw_mentions(body_text))
        first_ref: str | None = None
        thread_root_id = await self._thread_or_top(thread_root_id)

        for index, chunk in enumerate(chunks):
            card: dict[str, Any] = (
                {"cards_v2": cards_v2} if cards_v2 and index == len(chunks) - 1 else {}
            )
            try:
                res = await self.client.create_message(
                    space_id=channel_id,
                    text=chunk,
                    thread_name=thread_root_id,
                    line_breaks_kept=True,
                    **card,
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
            self._threads.note(res, started_thread=thread_root_id is None)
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
        an app, so the files stay in the Switch room. Where the room can be
        linked to (`_room_link`), the post carries a card listing the files
        with a button that opens it; opening the room asks for a Switch
        sign-in, so the link gives nothing to someone who is not in it.
        """
        escape = self.escape_label_for_body
        named = [
            escape(name) if size is None else f"{escape(name)} ({readable_size(size)})"
            for name, size in files
        ]
        room_link = await self._room_link(channel_id)
        if room_link is not None:
            what = named[0] if len(named) == 1 else f"{len(named)} files"
            verb = "is" if len(named) == 1 else "are"
            line = (
                f"📎 {what} {verb} in the Switch room. {self.display_name} takes "
                "no files from an app."
            )
        elif len(named) == 1:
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
        return await self._post_text(
            channel_id,
            sender_name,
            self.translate_outbound(body),
            thread_root_id,
            cards_v2=(
                [render_files_card(files, room_link)] if room_link is not None else None
            ),
        )

    async def _room_link(self, channel_id: str) -> str | None:
        """The https address that opens this space's room in Switch, or None
        where the server has no public address or the room is not found.

        The address is the server's handoff to Switch Console or the web
        dashboard (`ConsoleLink.gateway_url`). It names the room and carries
        no credential: whoever opens it signs in to Switch and sees the room
        only as one of its members.
        """
        base = self.gateway_public_url
        if (
            not base
            or self._session_factory is None
            or self._tenant_id is None
            or self._bridge_id is None
        ):
            return None
        try:
            async with tenant_session(self._session_factory, self._tenant_id) as db:
                room = await self._room_store.get_by_external_channel(
                    db, self._bridge_id, channel_id
                )
        except Exception:
            logger.warning(
                "Could not look up the Switch room of %s, so the notice about "
                "an agent's files goes without a link to it.",
                channel_id,
                exc_info=True,
            )
            return None
        if room is None:
            return None
        return ConsoleLink(page="room", id=room.id, tab=None, query="").gateway_url(
            base
        )

    # ── One person: private notices, direct chats and prompts ────────────────

    def is_placeholder_username(self, username: str) -> bool:
        """A person Google did not name was filed as `User`, or under their
        `users/…` id when the space would not name them either. Neither is
        anybody's name."""
        name = username.strip()
        return name == "User" or bool(_USER_RESOURCE_NAME.match(name))

    async def notify_privately(
        self,
        *,
        channel_id: str,
        channel_name: str | None,
        user_id: str,
        content: str,
        thread_root_id: str | None,
    ) -> None:
        """A message in the space that only `user_id` and the app see, in
        the thread their own message sits in.

        Where Google will not take a private message as a thread reply, it
        goes to the top of the space, still to that one person. A refusal of
        the private message itself is `PrivateNoticeRefused`; a rate limit or
        a failure on Google's side is raised as it is.
        """
        if not _USER_RESOURCE_NAME.match(user_id):
            raise PrivateNoticeRefused(
                f"{user_id!r} names no Google Chat user to show a message to"
            )
        thread = await self._thread_or_top(thread_root_id)
        for chunk in message_chunks(self.translate_outbound(content)):
            try:
                try:
                    await self.client.create_message(
                        space_id=channel_id,
                        text=chunk,
                        thread_name=thread,
                        private_viewer=user_id,
                        line_breaks_kept=True,
                    )
                except GoogleChatRefused as refused:
                    if thread is None or refused.status != 400:
                        raise
                    logger.info(
                        "Google Chat would not thread a private message in %s "
                        "(%s); sending it at the top of the space.",
                        channel_id,
                        refused,
                    )
                    thread = None
                    await self.client.create_message(
                        space_id=channel_id,
                        text=chunk,
                        private_viewer=user_id,
                        line_breaks_kept=True,
                    )
            except GoogleChatRefused as refused:
                if refused.status in (400, 403, 404):
                    raise PrivateNoticeRefused(str(refused)) from refused
                raise

    async def answer_command(self, command: InboundCommand, text: str) -> None:
        """Answer a slash command to whoever ran it and nobody else, as Chat
        showed the command itself only to them (`command.reply_ref`).

        The answer sits at the top of the space, or in the thread the command
        was typed in: a reply under the command would start a thread of its
        own. Where Google will not take it privately it is said in the same
        place for everyone, with a warning. Any other command is answered as
        the base answers it.
        """
        if command.reply_ref is None or command.channel_type == "direct":
            await super().answer_command(command, text)
            return
        try:
            await self.notify_privately(
                channel_id=command.channel_id,
                channel_name=command.channel_name,
                user_id=command.reply_ref,
                content=text,
                thread_root_id=command.root_id,
            )
            return
        except Exception:
            logger.warning(
                "Could not answer the slash command %s privately on Google "
                "Chat: answering in %s instead, where everyone in it sees it",
                command.command,
                command.channel_id,
                exc_info=True,
            )
        await self.admin_message(command.channel_id, text, command.root_id)

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """Tell one person their answer did not land, in a message only they
        see. A direct chat is private already, so there it is said plainly;
        where Google will not take the private message, it is said in the
        card's thread as the base says it."""
        try:
            if self._channel_types.get(channel_id) == "direct":
                await self.admin_message(
                    channel_id, self.escape_label_for_body(text), thread_ref
                )
            else:
                await self.notify_privately(
                    channel_id=channel_id,
                    channel_name=None,
                    user_id=actor_ref,
                    content=self.escape_label_for_body(text),
                    thread_root_id=thread_ref,
                )
            return
        except Exception as exc:
            logger.warning(
                "Could not tell %s alone in %s that their answer did not land "
                "(%s); saying it in the thread instead.",
                actor_ref,
                channel_id,
                exc,
            )
        await super().tell_actor(channel_id, actor_ref, actor_name, thread_ref, text)

    async def _direct_chat_with(self, user_external_id: str) -> str | None:
        """The space that is this person's direct chat with the Switch app,
        or None when they have never opened one."""
        space = await self.client.find_direct_message(user_external_id)
        name = (space or {}).get("name")
        if not name:
            return None
        self._channel_types[str(name)] = "direct"
        return str(name)

    def direct_prompt_unavailable(self) -> str | None:
        if self._on_interaction is None:
            return (
                "This Google Chat connection takes no button presses, so use "
                "the code instead."
            )
        return None

    async def send_direct_prompt(
        self, external_user_id: str, prompt: DirectPrompt
    ) -> str:
        """Message one person in their direct chat with the Switch app, with
        a button per label under the words.

        Only someone who already has that chat can be reached; anyone else is
        told to open it, or to use the code. A press arrives as a card's
        does, on the message this returns the name of.
        """
        try:
            space = await self._direct_chat_with(external_user_id)
        except (BridgeOperationError, httpx.HTTPError) as error:
            logger.warning(
                "Could not look up the Google Chat direct chat with %s for a "
                "prompt: %s",
                external_user_id,
                error,
            )
            raise DirectMessageUnavailable(
                "Google Chat didn't say whether this account has a chat with "
                "the Switch app, so use the code instead."
            ) from error
        if space is None:
            raise DirectMessageUnavailable(_PROMPT_NO_DIRECT_CHAT)
        try:
            posted = await self.client.create_message(
                space_id=space,
                text=self.translate_outbound(prompt.text),
                cards_v2=[render_prompt_buttons(prompt)],
            )
        except GoogleChatRefused as refused:
            if refused.status == 429:
                raise DirectMessageUnavailable(
                    "Google Chat is limiting Switch's messages right now, so "
                    "use the code instead."
                ) from refused
            if refused.status >= 500:
                raise
            raise DirectMessageUnavailable(
                "Google Chat wouldn't let Switch message this account, so use "
                "the code instead."
            ) from refused
        ref = posted.get("name")
        if not ref:
            raise BridgeOperationError(
                f"Google Chat posted a prompt in {space} and gave it no name"
            )
        return str(ref)

    def direct_prompt_link(self, message_ref: str) -> str | None:
        """The direct chat the prompt is in: Chat's web links open a
        conversation, not one message in it."""
        space = space_of_message(message_ref)
        if space is None:
            return None
        return f"https://chat.google.com/dm/{space.removeprefix('spaces/')}"

    async def settle_direct_prompt(self, message_ref: str, text: str) -> None:
        """Replace the prompt's words with `text` and take its buttons away."""
        try:
            await self.client.patch_message(
                message_name=message_ref,
                text=self.translate_outbound(text),
                cards_v2=[],
                update_mask="text,cardsV2",
            )
        except Exception as error:
            logger.warning(
                "Could not replace Google Chat prompt %s: %s. It was answered: %s",
                message_ref,
                error,
                text,
            )

    # ── Links and hints ──────────────────────────────────────────────────────

    async def channel_deeplink(self, external_channel_id: str) -> str | None:
        """Google Chat's web address for a space, which its desktop and
        mobile apps open too: `/dm/` for a direct chat or a group chat,
        `/room/` for a named space."""
        space = self.client._normalize_space_name(external_channel_id)
        kind = "dm" if await self._is_unnamed_chat(external_channel_id) else "room"
        return f"https://chat.google.com/{kind}/{space.removeprefix('spaces/')}"

    async def home_deeplink(self) -> str | None:
        return "https://chat.google.com/"

    def slash_invite_hint(self, channel_id: str) -> str | None:
        # Chat hands a slash command's tail over as typed, so it reads as the
        # `!` form does. Only the command: the caller's notice names it alone.
        return "`/invite-agent @agent-name`"

    # ── What a space lets Switch hear ────────────────────────────────────────

    async def _known_type(self, channel_id: str) -> ChannelType | None:
        """What kind of space this is, or None when Google would not say."""
        try:
            return await self.get_channel_type(channel_id)
        except (BridgeOperationError, httpx.HTTPError):
            return None

    async def _is_direct(self, channel_id: str) -> bool:
        return await self._known_type(channel_id) == "direct"

    async def _is_unnamed_chat(self, channel_id: str) -> bool:
        return await self._known_type(channel_id) in ("direct", "group")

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
        relayed or sent under, and Chat wants the thread's own name. What the
        message itself said when it was seen is believed first, then the shape
        of its name, and a message that neither covers is asked which thread
        it is in. A thread name is passed through. None when the message
        names no thread. A lookup Google refuses or does not answer raises.
        """
        if thread_root_id is None or "/threads/" in thread_root_id:
            return thread_root_id
        thread = self._threads.thread_of(thread_root_id)
        if thread is not None:
            return thread
        message = await self.client.get_message(thread_root_id)
        self._threads.note(message)
        return message.get("thread", {}).get("name") or None

    async def _thread_or_top(self, thread_root_id: str | None) -> str | None:
        """`_thread_for`, for words that may be said at the top of the space
        when the message they answer is gone, which is logged. Any other
        failure to find the thread raises, so nothing is moved because Google
        was slow to answer."""
        try:
            return await self._thread_for(thread_root_id)
        except GoogleChatRefused as refused:
            if refused.status != 404:
                raise
            logger.warning(
                "Google Chat no longer has %s, so the reply to it is posted at "
                "the top of the space: %s",
                thread_root_id,
                refused,
            )
            return None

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
                    f"*Only {delivered} of {total} parts of this message could be "
                    "delivered; Google Chat refused the rest.*"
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
        await self.client.patch_message(
            message_name=message_ref,
            text=_defuse_raw_mentions(new_content),
            update_mask="text",
        )

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        await self.client.delete_message(message_ref)

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        # Google Chat REST API does not support bot typing indicators; no-op
        pass

    async def _card_of(
        self, channel_id: str, agent_name: str, content: RichContent
    ) -> dict[str, Any]:
        rendering = await self.agent_rendering(agent_name)
        label, icon = rendering.field_label, rendering.icon_url
        if isinstance(content, TurnActivity):
            return render_turn_activity_card(content, label, avatar_url=icon)
        if isinstance(content, RequestCard):
            # A card draws no mention, so whoever answered is named in words.
            responder = content.responder_external_id
            return render_request_card(
                content,
                label,
                avatar_url=icon,
                responder_name=(
                    await self.consumer.person_name(responder, channel_id)
                    if responder
                    else None
                ),
            )
        raise ValueError(f"Unknown RichContent type: {type(content)}")

    def _rich_failure(
        self, error: Exception, what: str, content: RichContent, *, thread: bool
    ) -> Exception:
        """What a failed card post or redraw is raised as.

        `RichContentFailed` only where Google Chat answered no, so the caller
        may let go of its reservation and say the card elsewhere:
        `ThreadUnavailable` where what it could not find may be the thread,
        `RichContentThrottled` where it is still answering 429. An answer
        that never came, or a failure on Google's side, is returned as it is:
        the card may be there, and calling it refused would have it posted
        twice.
        """
        text = self.rich_fallback_text(content)
        if isinstance(error, BridgeCredentialError):
            return RichContentFailed(f"{what}: {error}", text=text)
        if not isinstance(error, GoogleChatRefused) or error.status >= 500:
            return error
        if error.status == 429:
            return RichContentThrottled(
                retry_after=error.retry_after or _DEFAULT_THROTTLE_WAIT_SECONDS,
                text=text,
            )
        if error.status == 404 and thread:
            return ThreadUnavailable(f"{what}: {error}", text=text)
        return RichContentFailed(f"{what}: {error}", text=text)

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        """Post a card, in the thread asked for or not at all.

        A card is never moved to a new thread or to the top of the space
        here: where the thread is gone this raises `ThreadUnavailable`, and
        the caller, which knows where the request was asked, decides.
        """
        card = await self._card_of(channel_id, agent_name, content)
        what = f"Google Chat refused the card in space {channel_id}"
        try:
            thread = await self._thread_for(thread_root_id)
            if thread_root_id is not None and thread is None:
                raise ThreadUnavailable(
                    f"{thread_root_id} names no thread in space {channel_id}",
                    text=self.rich_fallback_text(content),
                )
            res = await self.client.create_message(
                space_id=channel_id,
                cards_v2=[card],
                thread_name=thread,
                message_reply_option="REPLY_MESSAGE_OR_FAIL",
            )
        except (BridgeOperationError, BridgeCredentialError, httpx.HTTPError) as exc:
            failure = self._rich_failure(
                exc, what, content, thread=thread_root_id is not None
            )
            if failure is exc:
                raise
            raise failure from exc
        self._threads.note(res, started_thread=thread_root_id is None)
        msg_ref = res.get("name")
        if not msg_ref:
            raise BridgeOperationError(
                f"Google Chat posted a card in space {channel_id} and gave it no name"
            )
        return str(msg_ref)

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        """Redraw a card, unless its space was written to a moment ago.

        A redraw gives way to whatever else was just posted in the space, an
        answer above all: it raises `RichContentThrottled` for what is left
        of the second, so a redraw for the clock alone is skipped and one
        that shows a change is made right after.
        """
        wait = self.client.space_write_due_in(
            channel_id, spacing=SPACE_WRITE_SPACING_SECONDS
        )
        if wait > 0:
            raise RichContentThrottled(
                retry_after=wait, text=self.rich_fallback_text(content)
            )
        card = await self._card_of(channel_id, agent_name, content)
        try:
            await self.client.patch_message(
                message_name=message_ref,
                cards_v2=[card],
                update_mask="cardsV2",
            )
        except (BridgeOperationError, BridgeCredentialError, httpx.HTTPError) as exc:
            failure = self._rich_failure(
                exc,
                f"Google Chat refused the redraw of {message_ref}",
                content,
                thread=False,
            )
            if isinstance(failure, RichContentThrottled):
                self._redraws_held_until = time.monotonic() + failure.retry_after
            if failure is exc:
                raise
            raise failure from exc

    def rich_updates_held_for(self) -> float:
        return max(0.0, self._redraws_held_until - time.monotonic())

    async def remove_publication(self, channel_id: str, message_ref: str) -> None:
        """Delete a card this bridge posted. One Google Chat no longer has is
        gone already, which is logged and is the same answer."""
        try:
            await self.client.delete_message(message_ref)
        except GoogleChatRefused as refused:
            if refused.status == 404:
                logger.info(
                    "Google Chat no longer has %s in %s; it was removed already.",
                    message_ref,
                    channel_id,
                )
                return
            if refused.status == 429:
                raise RichContentThrottled(
                    retry_after=refused.retry_after or _DEFAULT_THROTTLE_WAIT_SECONDS,
                    text="",
                ) from refused
            raise RemovalFailed(
                f"Google Chat would not delete {message_ref}: {refused}"
            ) from refused
        except (BridgeOperationError, BridgeCredentialError, httpx.HTTPError) as exc:
            raise RemovalFailed(
                f"Google Chat did not confirm deleting {message_ref}: {exc}"
            ) from exc

    @classmethod
    def channel_creation_blocker(
        cls, connection_config: Mapping[str, object]
    ) -> str | None:
        """A space is created as a person, so a connection without a
        person's sign-in creates none."""
        if all(
            connection_config.get(key)
            for key in ("user_client_id", "user_client_secret", "user_refresh_token")
        ):
            return None
        return _NEEDS_SIGN_IN

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        """Create a named space as the person whose sign-in the connection
        holds, add this app to it, and subscribe to its events.

        A public channel is a space anyone in the organization can find and
        join; a private one is seen only by the people added to it. Google
        keeps space names unique in an organization, so a taken name is
        tried again with a number after it. The person who signed in is the
        space's first member and its manager.

        Where Google will not let the app be added, the space exists and
        Switch cannot post in it: it is returned with a note saying to add
        the app by hand, which is what makes it a room's channel.
        """
        if not self.auth_manager.has_user_oauth:
            raise ChannelCreationUnsupported(_NEEDS_SIGN_IN)
        if channel_type not in ("channel_public", "channel_private"):
            raise ChannelCreationUnsupported(
                "Google Chat lets Switch create named spaces only. A group chat "
                "or a direct chat is started by a person in Google Chat."
            )
        try:
            space = await self._create_space_named(
                name, topic, discoverable=channel_type == "channel_public"
            )
        except BridgeCredentialError as exc:
            raise BridgeOperationError(
                f"Google would not accept this connection's sign-in: {exc}"
            ) from exc
        space_name = str(space.get("name") or "")
        if not space_name:
            raise BridgeOperationError(
                f"Google Chat created the space {name!r} and gave it no name"
            )
        self._channel_types[space_name] = channel_type
        setup_note: str | None = None
        try:
            await self.client.add_member(space_name, "users/app", app=True)
        except (GoogleChatRefused, BridgeCredentialError) as refused:
            if not isinstance(refused, GoogleChatRefused) or refused.status != 409:
                logger.error(
                    "Google Chat created %s and would not add the Switch app to it: %s",
                    space_name,
                    refused,
                )
                setup_note = (
                    "Google Chat created the space but would not let Switch add "
                    "its app to it, so Switch can't post there yet. Open the "
                    "space in Google Chat, choose Add apps, and add the Switch "
                    f"app. Google said: {refused}"
                )
        if setup_note is None:
            await self.workspace_events_mgr.ensure_space_subscription(space_name)
        return CreatedChannel(
            id=space_name,
            name=str(space.get("displayName") or name),
            setup_note=setup_note,
        )

    async def _create_space_named(
        self, name: str, topic: str, *, discoverable: bool
    ) -> dict[str, Any]:
        """Create the space under `name`, or under `name 2`, `name 3` and so
        on while Google answers that the name is taken."""
        refused: GoogleChatRefused | None = None
        for attempt in range(1, _SPACE_NAME_ATTEMPTS + 1):
            display_name = name if attempt == 1 else f"{name} {attempt}"
            try:
                return await self.client.create_space(
                    display_name, topic, discoverable=discoverable
                )
            except GoogleChatRefused as error:
                if error.status != 409:
                    raise
                refused = error
        raise BridgeOperationError(
            f"Google Chat already has spaces named {name!r} and the next "
            f"{_SPACE_NAME_ATTEMPTS - 1} names tried: {refused}"
        )

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        known = self._channel_types.get(channel_id)
        if known is not None:
            return known
        return await self._read_channel_type(channel_id)

    async def _read_channel_type(self, channel_id: str) -> ChannelType:
        """Ask Google what kind of space this is, remember it, and report it
        so a room saved with another privacy follows."""
        space = await self.client.get_space(channel_id)
        channel_type = channel_type_of_space(space) or UNSAID_SPACE_TYPE
        self._channel_types[channel_id] = channel_type
        if self._on_channel_type_learned is not None:
            await self._on_channel_type_learned(channel_id, channel_type)
        return channel_type

    async def refresh_channel_types(self, channel_ids: list[str]) -> None:
        """Re-read each space's kind: a space can be made discoverable or
        private after its room was saved, and rooms saved before spaces were
        told apart were all filed as public."""
        for channel_id in channel_ids:
            try:
                await self._read_channel_type(channel_id)
            except Exception:
                logger.warning(
                    "Could not read whether Google Chat space %s is private; "
                    "its room keeps the type it was saved with until a read "
                    "succeeds",
                    channel_id,
                    exc_info=True,
                )

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        pass

    async def search_directory_users(self, query: str) -> list[DirectoryUser]:
        """Find people by the name Chat shows, among the members of the
        spaces this app is in.

        Google gives an app no directory to search and no email addresses,
        so someone in no connected space is not found until they are in one
        or have written to the app. Spaces are ignored on both sides, so
        "anasilva" finds "Ana Silva". The name is also the handle Switch
        files a person under when they first write.
        """
        needle = _spaceless(query)
        if not needle:
            return []
        people = await self._people_in_spaces()
        matches = [
            DirectoryUser(
                external_user_id=user_id,
                username=name,
                display_name=name,
                has_handle=False,
            )
            for user_id, name in people.items()
            if needle in _spaceless(name)
        ]
        matches.sort(key=lambda person: person.display_name.lower())
        return matches

    async def _people_in_spaces(self) -> dict[str, str]:
        """Everyone in this app's spaces, by `users/…` name, read at most
        once every `DIRECTORY_TTL_SECONDS`.

        A space whose members Google will not list is warned about and
        skipped. A reading cut short by its bounds says so in the log.
        """
        async with self._directory_lock:
            if time.monotonic() < self._directory_stale_at:
                return self._directory
            try:
                spaces = await self.client.list_spaces()
            except (BridgeOperationError, httpx.HTTPError) as exc:
                raise RuntimeError(
                    f"Google Chat would not list this app's spaces: {exc}"
                ) from exc
            people: dict[str, str] = {}
            names = [str(space["name"]) for space in spaces if space.get("name")]
            for space_name in names[:DIRECTORY_MAX_SPACES]:
                room = DIRECTORY_MAX_PEOPLE - len(people)
                if room <= 0:
                    break
                try:
                    memberships = await self.client.list_members(space_name, limit=room)
                except (BridgeOperationError, httpx.HTTPError) as exc:
                    logger.warning(
                        "Could not list the members of %s for an account "
                        "search; people only in that space are not found: %s",
                        space_name,
                        exc,
                    )
                    continue
                for membership in memberships:
                    member = membership.get("member") or {}
                    user_id, name = member.get("name"), member.get("displayName")
                    if member.get("type") == "HUMAN" and user_id and name:
                        people.setdefault(str(user_id), str(name))
            if len(names) > DIRECTORY_MAX_SPACES or len(people) >= DIRECTORY_MAX_PEOPLE:
                logger.warning(
                    "An account search read %d of this app's %d Google Chat "
                    "spaces and %d people; anyone past that is not found.",
                    min(len(names), DIRECTORY_MAX_SPACES),
                    len(names),
                    len(people),
                )
            self._directory = people
            self._directory_stale_at = time.monotonic() + DIRECTORY_TTL_SECONDS
            return people

    async def add_users_to_channel(
        self,
        channel_id: str,
        user_names: list[str],
        user_external_ids: list[str],
    ) -> list[str]:
        """Add people to a space as the person whose sign-in the connection
        holds, who has to be in the space themselves. Someone already in it
        counts as added, and so does someone Google invites instead of
        adding. Without a sign-in nobody can be added, and everyone is handed
        back as left out."""
        if not user_external_ids:
            return []
        if not self.auth_manager.has_user_oauth:
            logger.warning(
                "Nobody was added to Google Chat space %s: the connection "
                "holds no person's sign-in, and an app cannot add people.",
                channel_id,
            )
            return list(user_external_ids)
        left_out: list[str] = []
        for user_id in user_external_ids:
            try:
                await self.client.add_member(channel_id, user_id, app=False)
            except GoogleChatRefused as refused:
                if refused.status == 409:
                    continue
                logger.warning(
                    "Google Chat would not add %s to %s: %s",
                    user_id,
                    channel_id,
                    refused,
                )
                left_out.append(user_id)
            except (
                BridgeOperationError,
                BridgeCredentialError,
                httpx.HTTPError,
            ) as exc:
                logger.warning(
                    "Could not add %s to Google Chat space %s: %s",
                    user_id,
                    channel_id,
                    exc,
                )
                left_out.append(user_id)
        return left_out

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
        """Markdown as written, which Google Chat draws itself: headings,
        emphasis, links, lists, code and tables (`client.MARKUP_SYNTAX`). Any
        mention already in it is shown as written: a zero-width space after
        its `<` leaves it legible and unresolved, so text an agent echoed
        cannot notify a person, or the whole space with `<users/all>`."""
        return _defuse_raw_mentions(text)


def _spaceless(text: str) -> str:
    """`text` for matching a name: case folded, with every space dropped."""
    return "".join(text.casefold().split())


def _defuse_raw_mentions(text: str) -> str:
    return _RAW_MENTION.sub("<" + ZERO_WIDTH_SPACE, text)

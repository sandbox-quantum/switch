from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import time
import uuid
from collections import deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
)
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, TypeVar, cast

from fastapi import HTTPException
from sqlalchemy import Select, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.account_links import is_prompt_token, prompt_offer_in
from switch_core.accounts.suspension import (
    ACCOUNT_SUSPENDED_MESSAGE,
    owner_is_suspended,
)
from switch_core.agent_display_name import (
    agent_label_with_identifier,
    defuse_label_markup,
)
from switch_core.agent_secrets.forms import (
    ANSWER_ACTION,
    DELIVERIES,
    GONE,
    answer_card,
    answer_from_value,
    deliverable_machine,
    infer_delivery,
    waiting_request,
)
from switch_core.agent_secrets.requests import with_answer_button
from switch_core.agent_secrets.schemas import SECRETS_OFF
from switch_core.attachments import parse_attachment_group
from switch_core.box_cluster import box_cluster_on
from switch_core.bridges.agent.agent_change_requests import (
    CONFIRM_COMMAND,
    again_card,
    notice_card,
)
from switch_core.bridges.agent.commands import (
    AGENT_GREETING_KEY,
    LINK_YOUR_ACCOUNT,
    stop_control_frame,
)
from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    AgentPresentation,
    CardRejectedError,
    MessagePartlySent,
    PlatformAdapter,
    PlatformRefused,
    PlatformThrottled,
    PrivateNoticeRefused,
    RefusalKind,
    SupportsReadBack,
    SupportsSharedConnection,
    agent_identity,
    failure_without_message,
    gone_for_certain,
    refused_as_gone,
)
from switch_core.bridges.collaboration.error_kind import classify_bridge_error
from switch_core.bridges.collaboration.inbound_files import FileTooLarge
from switch_core.bridges.collaboration.inbound_limits import (
    DEFAULT_INBOUND_LIMITS,
    BridgeLimitReached,
    InboundLimits,
)
from switch_core.bridges.collaboration.link_prompts import answer_prompt
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    ChannelInUse,
    ChannelType,
    InboundAgentJoin,
    InboundAppJoin,
    InboundChannelRemoved,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    InboundMessageDeleted,
    InboundMessageEdited,
    InboundPostRefused,
    InboundReaction,
    InboundSecretAnswer,
    InboundUserJoin,
    InboundUserLeave,
    OutboundAttachment,
    PendingFile,
    SecretForm,
    readable_size,
)
from switch_core.bridges.collaboration.session.refusal import InboundActor, Refused
from switch_core.bridges.collaboration.session.renderers import INTERRUPT_ACTION
from switch_core.chat_account_links import (
    ACCOUNT_COMMANDS,
    CODE_REFUSED,
    LINK_USAGE,
    NOT_LINKED,
    confirm_with_code,
    unlink_account,
    way_back_to_switch,
    with_way_back,
)
from switch_core.clients.actor import Actor, ClientConfig, HumanActor, SystemActor
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AGENT_CHANGE_KEY,
    AGENT_CHANGE_SETTLED_KEY,
    AUTO_REPLY_FLAG,
    CARD_ANSWER_MARKER,
    PLATFORM_MARKER,
    RELAY_FAILED_ABOUT_KEY,
    SAID_FOR_AGENT_FLAG,
    SECRET_REQUEST_KEY,
    SECRET_REQUEST_STATE_KEY,
    SENDER_IS_APP_MARKER,
    AdminMessageType,
    OnBehalfOf,
    platform_on_behalf_of,
)
from switch_core.clients.mentions import mention_regex, mentionable_text
from switch_core.clients.workspace_consumer import RelayFailed
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.fingerprint import Fingerprint
from switch_core.db.integrity import is_unique_violation
from switch_core.db.models import (
    Agent,
    BridgeMessageMap,
    Client,
    ExternalUser,
    ExternalUserClaim,
    Message,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.bridge_message_map_store import (
    CARD_ANSWERER_ID,
    BridgeMessageMapStore,
)
from switch_core.db.stores.channel_connection_notice_store import (
    ChannelConnectionNoticeStore,
)
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import (
    ExternalUserStore,
    claimed_handle,
)
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.messaging_event_store import MessagingEventReceiptStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import (
    DIRECT_ROOM_DESCRIPTION,
    LINKED_CHANNEL_NAME_KEY,
    RoomStore,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.db.tenant_lookup import tenant_of_room
from switch_core.delivery.addressing import AddressingResolver
from switch_core.delivery.send_limits import (
    STOP_COMMANDS,
    MessageRefused,
    SendRateLimited,
)
from switch_core.events import typed_command
from switch_core.feature_flags import agent_secrets_enabled
from switch_core.invite_offers import (
    INVITE_OFFERS_KEY,
    InviteOffer,
    invite_card,
    invite_notice_text,
    invite_offers_content,
    invite_offers_in,
    offer_for,
    pressed_offer,
    suggested_invites,
)
from switch_core.logging_context import log_context
from switch_core.observability.catalogue import (
    BRIDGE_CALL_DURATION,
    BRIDGE_ERRORS,
    BRIDGE_EVENTS_IN,
    BRIDGE_EVENTS_OUT,
    MESSAGING_EVENTS_IGNORED,
)
from switch_core.observability.metrics import metrics
from switch_core.private_channel_rooms import notice_poster
from switch_core.process_lease import LEASE_TTL, RENEW_EVERY_SECONDS
from switch_core.provisioning import Provisioning
from switch_core.retention.platform_deletes import PlatformDeletions
from switch_core.room_invites import chat_invite_refusal, unnamed_inviter_may_invite
from switch_core.room_read_only import ReadOnlyState, RoomReadOnly, read_only_state
from switch_core.room_service import RoomAgentsFull, RoomCreateConfig, TakenOver
from switch_core.room_wide_mention import is_room_wide_mention
from switch_core.session_activity.bridge_answers import ApprovalAnswers
from switch_core.session_activity.listener import AgentSessionActivityListener
from switch_core.session_activity.publisher import (
    AgentSessionActivityPublisher,
)
from switch_core.session_activity.service import (
    AgentSessionActivityService,
    PlatformPerson,
)
from switch_core.sessions.attachments import normalise_mime_type
from switch_core.sessions.errors import SessionError
from switch_core.telemetry.attribution import (
    Attribution,
    attributed,
    bind_sender,
    chat_account_key,
)
from switch_core.telemetry.buddies import PersonsBuddy, buddy_of
from switch_core.telemetry.origins import agent_origins
from switch_core.telemetry.reactions import reaction_of
from switch_core.telemetry.service import TelemetryService, emit_safely_as
from switch_core.telemetry.snapshot import (
    AGENT_CLIENT_TYPE,
    HUMAN_CLIENT_TYPE,
    normalise_platform,
)
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.transport import (
    InboundMedia as TransportMedia,
)
from switch_core.transport import (
    InboundMessage as TransportMessage,
)
from switch_core.transport import (
    RoomRef,
    TransportError,
    writes_derived_from,
)
from switch_core.transport.cursors import BACKLOG_MAX_AGE
from switch_core.trust.attachments import AttachmentsVerdict, check_attachments
from switch_core.trust.client import (
    NullTrustClient,
    TrustCheckResult,
    TrustClient,
    check_message,
    trust_annotation,
    trust_is_active,
    trust_redaction_notice,
)
from switch_core.ui_spec import (
    UI_ACTION_PREFIX,
    UI_CONTENT_KEY,
    UI_POSITION_PREFIX,
    UI_PRESS_KEY,
    ButtonProps,
    UISpec,
    UISpecError,
    answerer_name,
    parse_ui_spec,
    pressed_button,
)

if TYPE_CHECKING:
    from switch_core.bridges.agent.protocol.agent_connections import (
        AgentConnectionRegistry,
    )
    from switch_core.clients.client_lifecycle_service import ClientLifecycleService
    from switch_core.clients.workspace_consumer import WorkspaceConsumer
    from switch_core.db.models import Room
    from switch_core.events import CommandEvent
    from switch_core.room_service import RoomService


logger = logging.getLogger(__name__)


_LOG_ID = re.compile(r"[A-Za-z0-9._:@-]{1,128}")


def _log_platform(bridge: object) -> str:
    """The platform name for a hand-in failure's log line. Read defensively: a warning must
    never be what breaks the hand-in it reports, and some tests build the core
    with `__new__` and set only the fields they use."""
    platform = getattr(bridge, "_bridge_type", None)
    return platform if isinstance(platform, str) and platform else "<unknown>"


def _platform_name(bridge: object) -> str:
    """The platform as a person reads it ("Slack", "Google Chat"), for a line
    told to whoever sent a file."""
    platform = getattr(bridge, "_bridge_type", None)
    if not isinstance(platform, str) or not platform:
        return "the messaging app"
    return platform.replace("_", " ").title()


_NO_ROOM_EVERY_S = 3600.0
# How long whose account a chat account is linked to is kept, and how many
# chat accounts at most.
_LINKED_PERSON_TTL_SECONDS = 600.0
_LINKED_PEOPLE_MAX = 10_000
_NO_ROOM_MAX_CHANNELS = 4096
#: (platform, channel) -> (when its last no-room WARN was logged, drops since).
_no_room_seen: dict[tuple[str, str], tuple[float, int]] = {}


def _confirmed_claims(bridge_id: str, external_user_id: str) -> Select[tuple[str]]:
    """The Switch users who have confirmed the chat account `external_user_id`
    on bridge `bridge_id`."""
    return (
        select(ExternalUserClaim.user_id)
        .join(ExternalUser, ExternalUser.id == ExternalUserClaim.external_user_id)
        .where(
            ExternalUser.bridge_id == bridge_id,
            ExternalUser.external_user_id == external_user_id,
            ExternalUserClaim.verified_at.is_not(None),
        )
    )


def _warn_no_room(platform: str, channel_id: str, message_ref: str) -> None:
    """A post dropped because its channel has no room: at most one WARN per
    channel an hour, with how many were dropped since the last one, so a bot
    sitting in channels that aren't Switch rooms can't fill the log."""
    key = (platform, channel_id)
    now = time.monotonic()
    last = _no_room_seen.get(key)
    if last is not None and now - last[0] < _NO_ROOM_EVERY_S:
        _no_room_seen[key] = (last[0], last[1] + 1)
        return
    if last is None and len(_no_room_seen) >= _NO_ROOM_MAX_CHANNELS:
        _no_room_seen.pop(next(iter(_no_room_seen)))
    _no_room_seen[key] = (now, 0)
    logger.warning(
        "[BRIDGE-IN] hand-in dropped: platform=%s channel=%s post=%s reason=no_room "
        "dropped_since_last=%d",
        platform,
        _log_id(channel_id),
        _log_id(message_ref),
        last[1] if last is not None else 0,
    )


def _log_id(value: object) -> str:
    """A platform id as a log field: kept when it looks like an id, else
    `<other>`, so a log line never carries text a sender chose."""
    if isinstance(value, str) and _LOG_ID.fullmatch(value):
        return value
    return "<none>" if value is None else "<other>"


# (bridge type, agent name, failure) of identity provisioning failures already
# logged as a warning by this process; see `_sync_agent_identities`.
_IDENTITY_FAILURES_SEEN: set[tuple[str, str, str]] = set()
_IDENTITY_FAILURES_SEEN_MAX = 2000

_InboundEventT = TypeVar(
    "_InboundEventT",
    InboundInteraction,
    InboundMessage,
    InboundCommand,
    InboundAgentJoin,
    InboundUserJoin,
    InboundUserLeave,
    InboundAppJoin,
    InboundMessageDeleted,
    InboundMessageEdited,
    InboundChannelRemoved,
    InboundReaction,
    InboundSecretAnswer,
    InboundPostRefused,
)

# A person posting from Switch Console, as `clients.type` names them
# (`switch_core.chats.MEMBER_CLIENT_TYPE`; not imported, as that package
# reaches back into the bridges).
_MEMBER_CLIENT_TYPE = "member"

# How long to wait for a freshly-invited external-user human actor to actually join a
# room before giving up on relaying its message.
HUMAN_JOIN_TIMEOUT = 30.0

# How long to hold an incomplete outbound attachment group before relaying the
# parts that arrived, flagged as incomplete (see _schedule_outbound_group_flush).
OUTBOUND_GROUP_TIMEOUT_SECONDS = 5.0

# How old a claim on a room message going out (`_claim_outbound`) must be,
# still with no post, before it is taken to be from a holder that died
# between claiming and posting, and claimed again. Under the soonest the next
# holder can read the message after such a death: the process lease lapsing
# (`LEASE_TTL` after its last renewal, which came at most `RENEW_EVERY_SECONDS`
# before the claim). Only one process holds the bridge at a time, so no live
# post in flight is ever read by another holder this soon.
_UNPOSTED_CLAIM_LAPSES_AFTER = timedelta(
    seconds=LEASE_TTL.total_seconds() - 2 * RENEW_EVERY_SECONDS
)

# How long to wait for the person behind a human actor's client row that
# another process has just written, before giving up on telling whose it is.
# That process writes the `ExternalUser` right after the client.
_HUMAN_ACTOR_MINTING_SECONDS = 2.0

# How far before the last holder let go of a bridge its next holder reads
# back from: it stops listening a moment before it lets go, and the
# platform's clock is not the database's.
_READ_BACK_MARGIN = timedelta(seconds=30)

# The same, for the read-back once the platform's delivery has settled
# (`PlatformAdapter.listening_settles_seconds`): only the platform's clock
# against this process's.
_SETTLING_MARGIN = timedelta(seconds=5)

# How long a bridge taken over waits for its platform's live events to reach
# it before it says it is still waiting (it reads back once they do, so
# nothing said falls between the two); how often it looks; how long a live
# message waits for the read-back under way; and how long a bridge let go of
# before its read-back ran reads back as it stops, inside the hand-over's own
# budget (`main._HAND_OVER_SECONDS`).
_READ_BACK_WAIT_SECONDS = 60.0
_READ_BACK_POLL_SECONDS = 0.25
_READ_BACK_HOLD_SECONDS = 30.0
_READ_BACK_ON_STOP_SECONDS = 5.0

# Set inside a read-back, so what it hands on is not held behind itself.
_READING_BACK: ContextVar[bool] = ContextVar("bridge_reading_back", default=False)

# How long a post the platform says it never delivered waits for the bridge
# to record which room message it was, and how often it looks: the platform
# can say so before the send that posted it has been settled
# (`_settle_outbound`).
_POST_REFUSED_MAP_WAIT_SECONDS = 45.0
_POST_REFUSED_MAP_POLL_SECONDS = 3.0

# The in-room commands a buddy chat (the app's direct chat that is a person's
# room with their switch-buddy) refuses: each changes who or what is in the
# room, or how a message there reaches an agent. A buddy chat stays just the
# person and their buddy, so another agent, another person, an alias, a room
# admin or a routing choice has no place in it; a room in Switch is where
# those belong.
BUDDY_CHAT_REFUSED_COMMANDS = frozenset(
    {
        "invite-agent",
        "remove-agent",
        "remove-user",
        "set-alias",
        "remove-alias",
        "add-room-admin",
        "remove-room-admin",
        "assign-agent",
        "unassign-agent",
        "routing",
        "follow-ups",
        "auto-route",
    }
)

BUDDY_CHAT_REFUSAL = (
    "🚫 This chat is just you and your switch-buddy, so it can't take other "
    "agents or room changes. Ask your buddy, or use a room in Switch."
)


def _is_thread_reply(content: Mapping[str, object]) -> bool:
    relates = content.get("m.relates_to")
    return isinstance(relates, dict) and relates.get("rel_type") == "m.thread"


def _named_as_a_word(label: str, body: str) -> re.Match[str] | None:
    """Where `body` first names someone called `label` on its own: not as
    part of a longer word, a handle or an address (an agent called "MaxBot"
    beside a person called "Max")."""
    return re.search(rf"(?<![\w@.]){re.escape(label)}(?![\w])", body)


def _said_by_switch(content: Mapping[str, object]) -> bool:
    """Whether a room message is Switch speaking rather than an agent's own
    words: a command's result or another notice from the admin client, an
    agent's answer to a room command, or an automatic reply. Where it answers
    a post goes by `PlatformAdapter.answer_thread`."""
    return (
        ADMIN_MARKER in content
        or SAID_FOR_AGENT_FLAG in content
        or AUTO_REPLY_FLAG in content
    )


_REASON_CHARS = 300


def _short_reason(error: Exception) -> str:
    """An error's own words, cut to a length a room notice can carry."""
    text = " ".join(str(error).split()) or type(error).__name__
    return text if len(text) <= _REASON_CHARS else text[: _REASON_CHARS - 1] + "…"


@dataclass
class _PendingOutboundGroup:
    """Files of a multi-attachment message seen so far, keyed by group index."""

    total: int
    # The room the group is in (its transport id) and the lowest `messages.seq`
    # among its files so far: the bridge's progress in the room is held back
    # to before it until the group is posted (`held_from`), so whoever holds
    # the bridge next posts it if this process stops first.
    room_id: str
    from_seq: int
    # The first of its files to arrive, which says who sent the post and in
    # which thread, for a notice about it.
    lead: TransportMedia
    parts: dict[int, OutboundAttachment] = field(default_factory=dict)
    # Files of it that cannot be relayed (over the relay cap, or not
    # downloaded), by group index: their name and size, said in the post so
    # the group still completes and goes out as one.
    unrelayed: dict[int, tuple[str, int | None]] = field(default_factory=dict)
    # The room event of each file, by group index.
    event_ids: dict[int, str] = field(default_factory=dict)
    caption: str | None = None

    def arrived(self) -> int:
        return len(self.parts) + len(self.unrelayed)


# How many people a bridge remembers telling something about a message of
# theirs that went nowhere (`_lobby_notice_due`); how often one is told is the
# adapter's `lobby_notice_every_seconds`.
_LOBBY_NOTICE_SENDERS_MAX = 4096

# The window an adapter's `lobby_notices_per_day` counts over.
_LOBBY_NOTICE_DAY_SECONDS = 86400.0

# How many refused account commands (`!link-account` with a code that matches
# nothing, `!unlink-account` from an account with no links) one sender is
# answered in a day on an app with a daily cap. A wrong code is worth a second
# and third try; a stream of them is not worth the app's standing.
_ACCOUNT_REFUSALS_PER_SENDER_PER_DAY = 3

# How many commands one person may type in the app's direct chat in a minute.
# The rest are not run, and only the first of them is answered, until a minute
# has passed with fewer: every answer is a call against the bot's budget at
# its platform, which one person typing on would otherwise spend for every
# room the bridge serves. A command that stops an agent in the person's own
# buddy room is never held back (`_stops_an_agent_in_own_buddy_room`).
LOBBY_COMMANDS_PER_MINUTE = 6
_LOBBY_COMMAND_WINDOW_SECONDS = 60.0


@dataclass
class _LobbyCommands:
    """The commands one person typed in the app's direct chat in the last
    minute (`_lobby_command_allowed`): when each arrived, run or not, and
    whether they were told of the limit since one was last run."""

    arrived: deque[float]
    told: bool


# How long a channel the app was just added to waits before saying it has no
# agents, on a platform where the add can carry an invite
# (`invite_may_follow_the_add`): long enough for that invite to arrive.
NO_AGENTS_NOTICE_GRACE_SECONDS = 10.0

# How many membership events (joins and leaves, `_MEMBERSHIP_EVENTS`) one
# bridge handles at once. Each holds database sessions while it is handled,
# and a platform sends hundreds together: a user group added to a channel is
# one join per person. Messages, commands and button presses are never held
# behind them.
MEMBERSHIP_EVENTS_AT_ONCE = 8
_MEMBERSHIP_EVENTS = frozenset(
    {"agent_joined", "user_joined", "user_left", "app_joined"}
)

# Set while a membership event is handled, so one handled from inside another
# does not wait for a slot its caller already holds.
_HANDLING_MEMBERSHIP: ContextVar[bool] = ContextVar(
    "handling_membership", default=False
)


# How long the start sweep waits between two channels it tells, so a bridge
# with many channels owed the notice (all of them, the first time it starts
# with this) posts at a pace every platform's rate limit allows rather than in
# one burst. The adapters' own throttling still applies to each post.
CONNECTION_NOTICE_SPACING_SECONDS = 1.0

# Posted once into a channel when it is bound to a Switch room, as the bridge
# itself, so nobody in it is read by AI agents without being told.
CONNECTION_NOTICE = (
    "This channel is connected to Switch. AI agents in this channel's Switch "
    "room can read the messages posted here, and Switch stores them."
)


class ConnectionNoticeNotPosted(Exception):
    """The platform took no post of the connection notice."""


def _buddy_unavailable_notice(
    *,
    sender_name: str,
    platform: str,
    linked: bool,
    gateway_public_url: str | None,
    channel_agents: list[tuple[str, str]] | None,
    invite_command: str,
) -> str:
    """What someone who reached for their switch-buddy through the app is
    told when they have none to reach: no Switch account linked to this chat
    account (`linked` False), or no buddy. `channel_agents` is None in the
    app's direct chat, and in a channel the agents there, as (name,
    description), with how to invite another."""

    def link(label: str, path: str) -> str:
        if gateway_public_url is None:
            return f"{label} in Switch"
        return f"[{label}]({gateway_public_url.rstrip('/')}{path})"

    again = "write here again" if channel_agents is None else "tag Switch again"
    if channel_agents is None:
        opening = "👋 Hi, I'm Switch. Write here and your switch-buddy answers, but "
    else:
        opening = f"👋 Hi {sender_name}, tagging Switch reaches your switch-buddy, but "
    if linked:
        text = (
            f"{opening}you don't have one yet. {link('Set it up', '/')}, then {again}."
        )
    else:
        text = (
            f"{opening}this {platform} account isn't linked to a Switch account "
            "yet.\n"
            f"• **Already use Switch?** {link('Link this account', '/settings/messaging-apps')}, "
            f"then {again}.\n"
            f"• **New to Switch?** {link('Get started', '/')}"
        )
    if channel_agents is None:
        return text
    if channel_agents:
        listed = "\n".join(
            f"• @{name}: {description}" if description else f"• @{name}"
            for name, description in channel_agents
        )
        text += (
            f"\n\n**Agents in this channel**\n{listed}\n"
            f"Tag one of them directly. To add another, use {invite_command}."
        )
    else:
        text += f"\n\nNo agents are in this channel yet. Add one with {invite_command}."
    return text


def _no_agents_notice(
    slash_hint: str | None,
    replies_and_commands: str | None,
    *,
    announcing_connection: bool = False,
) -> str:
    """The agentless-room notice, carrying only the invite forms this bridge has.

    With `announcing_connection` it opens with `CONNECTION_NOTICE`, so a
    channel owed both is told in one post.

    The `!` form works everywhere the bot sees ordinary messages. The slash
    form does not — whether it exists at all, and how an argument is spelled,
    are both per-platform — so the adapter supplies that line, or none on a
    platform with no slash commands.

    `replies_and_commands` is set for a chat that hands the bot nothing else
    (a Telegram group with Group Privacy on, a Discord server whose app may
    not read messages, a Teams group chat): there a typed `!invite-agent` and
    an @-mention of an agent never arrive, so only the slash command is
    offered, and the adapter's sentence says what does reach an agent. With
    no slash command, that sentence says how to add one too.
    """
    opening = (
        f"👋 {CONNECTION_NOTICE}\n\n"
        "There are no agents in that room yet, so no one is here to respond to "
        "messages."
        if announcing_connection
        else "👋 I've linked this channel to a new Switch room, but there are no "
        "agents in it yet — so no one is here to respond to messages."
    )
    if replies_and_commands is not None and slash_hint:
        return (
            f"{opening}\n\n"
            "**To add an agent**, send the command from the menu (swap in the "
            f"agent you want):\n• {slash_hint}.\n\n"
            f"{replies_and_commands}"
        )
    if replies_and_commands is not None:
        return f"{opening}\n\n{replies_and_commands}"
    typed = "• `!invite-agent @agent-name` — type it here in the channel"
    invites = f"{typed}, or\n• {slash_hint}." if slash_hint else f"{typed}."
    return (
        f"{opening}\n\n"
        "**To add an agent**, invite one by name (swap in the agent you want):\n"
        f"{invites}\n\n"
        "Once an agent is in the room, @-mention it here and it'll pick up the "
        "conversation."
    )


# Held while a card press is relayed: a mark goes in once its message reaches
# the send, after which a failure may still have delivered it.
_PRESS_SENDING: ContextVar[list[bool] | None] = ContextVar(
    "press_sending", default=None
)


def _mark_sending() -> None:
    sending = _PRESS_SENDING.get()
    if sending is not None:
        sending.append(True)


def _inert(text: str) -> str:
    """Text a card's author wrote, unable to address anyone once it is a
    person's message: no `@name`, and no `<@U…>` or `<!channel>` for
    `translate_inbound` to turn into one."""
    return defuse_label_markup(text)


def _inbound_extra_content(
    msg: InboundMessage, check: TrustCheckResult | None, *, answered_card: bool
) -> dict[str, object] | None:
    extra = dict(msg.extra_content)
    if check is not None and (
        check.redacted_content is not None or trust_annotation(check) is not None
    ):
        # A press repeats its text here; once Switch Trust changed or flagged
        # that text, the raw copy must not ride along.
        extra.pop(UI_PRESS_KEY, None)
    if msg.sender_is_app:
        extra[SENDER_IS_APP_MARKER] = True
    if answered_card:
        extra[CARD_ANSWER_MARKER] = True
    return extra or None


def _post_source(bridge_id: str, channel_id: str, message_ref: str) -> str:
    """What a platform post's room rows are numbered from: the post's own
    reference on its channel of this bridge, the same each time the platform
    delivers it.

    A platform may deliver one post twice. Slack sends a Socket Mode event
    again when its acknowledgement did not arrive, as when the process holding
    the bridge stopped between storing the post and acknowledging it, and a
    webhook platform retries a delivery it saw fail. The second delivery finds
    the rows written and writes nothing new."""
    return f"{bridge_id}\x1f{channel_id}\x1f{message_ref}"


# How many times a press draws its invite notice again while presses beside
# it keep changing who is in the room (`_redraw_invite_notice`).
_INVITE_REDRAWS = 4


def _invite_read_only_notice(state: ReadOnlyState) -> str:
    """What someone pressing Invite is told when their room takes no posts."""
    if state == "frozen":
        return (
            "🧊 No agent was invited: a workspace admin has frozen this room in "
            "Switch, so nothing changes in it until they unfreeze it."
        )
    return (
        "No agent was invited: this room is archived in Switch. Its owner or a "
        "room admin can unarchive it."
    )


def _read_only_notice(refused: RoomReadOnly) -> str:
    """What a person is told when their room took no post from them."""
    if refused.state == "frozen":
        return (
            "🧊 Your message was not delivered: a workspace admin has frozen "
            "this room in Switch, so nothing new can be posted in it until "
            "they unfreeze it. Agents can't see your message."
        )
    return (
        "Your message was not delivered: this room is archived in Switch, so "
        "nothing new can be posted in it. Its owner or a room admin can "
        "unarchive it. Agents can't see your message."
    )


class CollaborationCore:
    # Tests assemble a CollaborationCore with `__new__`; these read as "not wired",
    # and the bridge as held here, as it is in a deployment of one process.
    _activity_publisher: AgentSessionActivityPublisher | None = None
    _approval_answers: ApprovalAnswers | None = None
    _active: bool = True
    _read_back_owed: datetime | None = None
    _read_back_task: asyncio.Task[None] | None = None
    _connection_notice_task: asyncio.Task[None] | None = None
    _read_back_done: asyncio.Event | None = None
    _identities_begun: asyncio.Event | None = None
    _receipts = MessagingEventReceiptStore()
    _inbound_limits: InboundLimits = DEFAULT_INBOUND_LIMITS
    _downloads: asyncio.Semaphore | None = None
    # Where links a chat account confirms here are reported.
    _telemetry: TelemetryService | None = None
    # Whose Switch account each chat account that spoke is linked to
    # (`_linked_person`): until when, and who.
    _linked_people: dict[str, tuple[float, str | None]] = {}
    # (channel id, "post", "partial" or "card", agent id or None) for each
    # failure to reach a channel its room has been told about, until something
    # of that kind gets through there again (`_tell_room_relay_failed`).
    # Replaced rather than mutated, so this default is never shared.
    _relay_failures_told: frozenset[tuple[str, str, str | None]] = frozenset()

    def __init__(
        self,
        *,
        bridge_id: str,
        bridge_tenant_id: str,
        bridge_type: str,
        bridge_display_name: str,
        adapter: PlatformAdapter,
        room_store: RoomStore,
        external_user_store: ExternalUserStore,
        bridge_message_map_store: BridgeMessageMapStore,
        channel_connection_notice_store: ChannelConnectionNoticeStore,
        agent_store: AgentStore,
        client_store: ClientStore,
        room_service: RoomService,
        client_lifecycle: ClientLifecycleService,
        provisioning: Provisioning,
        session_factory: async_sessionmaker[AsyncSession],
        id_server_name: str,
        workspace_consumer_transport_user_id: str,
        max_attachment_bytes: int,
        session_activity_listener: AgentSessionActivityListener,
        session_activity_service: AgentSessionActivityService,
        connections: AgentConnectionRegistry,
        active: bool,
        telemetry: TelemetryService | None,
        trust_client: TrustClient = NullTrustClient(),
    ) -> None:
        self._bridge_id = bridge_id
        # Whether this process holds the bridge (`ownership.py`): it listens to
        # the platform, relays the rooms out to it and draws session activity
        # there. Every other process runs the bridge too, quietly, to serve
        # the requests and webhooks that reach it.
        self._active = active
        self._telemetry = telemetry
        self._linked_people = {}
        # The tenant of this bridge's own row. Read once here because it is
        # immutable, but never *bound* for the life of anything: each unit of
        # work binds it at the point it acts, and room-scoped work binds the
        # room's tenant instead. The schema makes those the same value —
        # `rooms` has a composite foreign key to `collaboration_bridges` on
        # `tenant_id` — but the code does not lean on that, so a room whose
        # tenant somehow differs is still handled under its own.
        self._bridge_tenant_id = bridge_tenant_id
        self._bridge_type = bridge_type
        self._bridge_display_name = bridge_display_name
        self._adapter = adapter
        self._room_store = room_store
        # The bridge's rooms as `reload_channel_map` last read them here.
        self._channel_map_fingerprint: Fingerprint | None = None
        self._external_user_store = external_user_store
        self._user_store = UserStore()
        self._bridge_message_map_store = bridge_message_map_store
        self._channel_connection_notice_store = channel_connection_notice_store
        self._message_store = MessageStore()
        self._agent_store = agent_store
        self._client_store = client_store
        self._room_service = room_service
        self._client_lifecycle = client_lifecycle
        self._provisioning = provisioning
        self._session_factory = session_factory
        self._id_server_name = id_server_name
        self._workspace_consumer_transport_user_id = (
            workspace_consumer_transport_user_id
        )
        self._max_attachment_bytes = max_attachment_bytes
        self._trust_client = trust_client
        self._platform_deletions = PlatformDeletions()

        self._channel_to_room: dict[str, tuple[str, str]] = {}
        self._room_to_channel: dict[tuple[str, str], str] = {}
        # Every reload of the rooms' rows takes a stamp as it begins, and so
        # does every mapping made or removed here. A room's mapping was
        # settled by the newest of those that has acted on it
        # (`_mapping_stamped`); an older reload that finishes later leaves it
        # alone, whatever order they finish in. A read of one room's row that
        # began before the newest reload is older than what that reload found,
        # whether or not the reload saw the room (`_reloaded_stamp`).
        self._mapping_stamps = 0
        self._mapping_stamped: dict[tuple[str, str], int] = {}
        self._reloaded_stamp = 0
        # Switch room id -> its tenant. Filled by `add_room_mapping`, which is
        # the one way a room enters the channel maps at all, so a room that
        # has a channel mapping always has a tenant here — including rooms
        # created long after this bridge started. See `_room_tenant`.
        self._room_tenants: dict[str, str] = {}
        self._human_actors: dict[str, str] = {}
        # External user ids whose stored name is known not to be a platform id,
        # so the placeholder repair does not re-ask the database once per
        # message. One-way, so a cached answer cannot go stale — see
        # _repair_placeholder_username.
        self._names_known_good: set[str] = set()
        # Senders known to be people on this bridge, and senders known not to
        # be: a person first seen by another process is found in the database
        # once (`_is_human_sender`), and an agent is asked about once.
        self._human_user_ids: set[str] = set()
        self._not_human_user_ids: set[str] = set()
        self._channel_locks: dict[str, asyncio.Lock] = {}
        # Held while a channel's post is handled, so its posts reach the room
        # in the order they arrived (`_handle_post`).
        self._channel_order: dict[str, asyncio.Lock] = {}
        self._human_actor_locks: dict[str, asyncio.Lock] = {}
        # Who was told agents don't answer in the app's direct chat, or that
        # the bridge takes no one new, and when (`_lobby_notice_due`).
        self._lobby_notice_sent: dict[str, float] = {}
        # Who was told, in a channel other than the app's direct chat, that
        # the bridge is at a limit, and when, by sender and channel
        # (`_limit_notice_due`).
        self._limit_notice_sent: dict[tuple[str, str], float] = {}
        # When each lobby notice of the last day went out, for the adapter's
        # daily cap, and when the cap last stopped one
        # (`_lobby_notice_allowed_today`).
        self._lobby_notices_today_in_this_process: deque[float] = deque()
        self._lobby_cap_said_at: float | None = None
        # When each sender was last answered a refused account command in the
        # app's direct chat (`_account_refusal_allowed`).
        self._account_refusals: dict[str, deque[float]] = {}
        # When each command typed in the app's direct chat in the last minute
        # arrived, per sender (`_lobby_command_allowed`).
        self._lobby_commands: dict[str, _LobbyCommands] = {}
        # Channels Switch is itself provisioning right now (outbound room
        # creation / bridge change). The bot auto-joins a channel the instant
        # it is created, which fires an inbound join before the room↔channel
        # mapping is committed — auto-room-creation for such a channel would
        # spawn a duplicate room. Handlers skip adoption while a channel is in
        # this set. See begin_provisioning / end_provisioning.
        self._provisioning_channels: set[str] = set()
        # Outbound multi-attachment messages still assembling, with their
        # safety-net timers. Cleared on completion or timeout so a group that
        # never completes cannot leak.
        self._outbound_groups: dict[str, _PendingOutboundGroup] = {}
        self._outbound_group_timers: dict[str, asyncio.TimerHandle] = {}
        # Incomplete groups whose timeout is posting what arrived. Out of
        # `_outbound_groups`, so a late file of one starts a group of its own,
        # and still holding the room's progress back until posted.
        self._flushing_outbound_groups: list[_PendingOutboundGroup] = []
        # Room-event -> external-post anchors written synchronously right after
        # room_send, before the durable _record_message_map commit, so a fast
        # command reply relayed during that DB await still resolves the command's
        # thread root instead of dropping to the channel root. Popped on commit.
        # Same race class as _provisioning_channels. See _prerecord_message_map.
        self._pending_message_maps: dict[str, str] = {}
        # Identity provisioning runs in the background — see _create_agent_identities.
        self._identity_task: asyncio.Task[None] | None = None
        # Agents given an identity by this copy of the bridge, so one deleted
        # by another process is let go of here too.
        self._provisioned_agents: dict[str, AgentIdentity] = {}
        # The tenant's agents as this copy last read them, by agent id, and
        # which agent each client is, kept up to date by reading only the
        # agents a change names (`_update_agent_identities`). None until a
        # run has read them all.
        self._agent_view: dict[str, AgentIdentity] | None = None
        self._agent_of_client: dict[str, str] = {}
        # Whether every agent has to be read again, and the clients whose
        # agents do, for the provisioning run going or the next one.
        self._identities_stale = False
        self._identities_owed: set[str] = set()
        self._channel_type_refresh_task: asyncio.Task[None] | None = None
        self._connection_notice_task: asyncio.Task[None] | None = None
        # Lining rooms up with their channels' member lists: one pass over
        # every room at start, and one per channel the app is added to.
        self._member_sync_tasks: set[asyncio.Task[None]] = set()
        # The channels waiting for that run, whether every live room's is
        # (`_sync_members_soon(None)`), and whether the run is going.
        self._member_sync_pending: dict[str, None] = {}
        self._member_sync_everything = False
        self._member_sync_running = False
        self._membership_slots = asyncio.Semaphore(MEMBERSHIP_EVENTS_AT_ONCE)
        # Removals Switch asked the platform for, by (channel, person): who
        # asked, and when. The platform's own leave event for one names that
        # person as the remover, as Switch's call would have.
        self._expected_removals: dict[tuple[str, str], tuple[str | None, float]] = {}
        # Turns and request cards from the tables the host reports to, pushed
        # as they change. Only where the platform draws session activity.
        self._connections = connections
        self._session_activity_service = session_activity_service
        self._activity_publisher = (
            AgentSessionActivityPublisher(
                adapter=adapter,
                bridge_id=bridge_id,
                bridge_type=bridge_type,
                bridge_name=bridge_display_name,
                tenant_id=bridge_tenant_id,
                listener=session_activity_listener,
                session_factory=session_factory,
                agent_online=connections.is_live,
                channel_gone=self._unlink_gone_channel,
            )
            if adapter.draws_session_activity
            else None
        )
        self._approval_answers = (
            ApprovalAnswers(
                bridge_id=bridge_id,
                service=session_activity_service,
                session_factory=session_factory,
                identify=self._identify_actor,
                is_first_reply=adapter.is_first_reply,
                is_direct_chat=adapter.is_direct_chat,
            )
            if adapter.draws_session_activity
            else None
        )

    @property
    def adapter(self) -> PlatformAdapter:
        return self._adapter

    def relays_room(self, room_id: str) -> bool:
        """Whether a message in this Switch room reaches the platform now.

        A bridge is registered before `start` has loaded its channel map, and a
        room it has no channel for is dropped by `handle_outbound_message`, so
        being registered is not the same as relaying."""
        return self._find_channel(room_id=room_id) is not None

    @property
    def tenant_id(self) -> str:
        return self._bridge_tenant_id

    @property
    def bridge_type(self) -> str:
        """The collaboration platform this bridge talks to."""
        return self._bridge_type

    def log_scope(
        self, channel_id: str | None = None
    ) -> contextlib.AbstractContextManager[None]:
        """Name this bridge, and the channel and its room when given, on every
        line logged inside."""
        fields: dict[str, str | None] = {}
        if channel_id:
            room_ids = self._channel_to_room.get(channel_id)
            fields = {
                "channel_id": channel_id,
                "room_id": room_ids[0] if room_ids else None,
            }
        return log_context(
            bridge="collaboration",
            platform=self._bridge_type,
            bridge_id=self._bridge_id,
            bridge_name=self._bridge_display_name,
            **fields,
        )

    @contextlib.asynccontextmanager
    async def _channel_scope(self, channel_id: str) -> AsyncIterator[None]:
        """Work on one channel: bound to its room's tenant (the bridge's while
        it has no room), as `_traced` binds an inbound event, and logged with
        `log_scope`."""
        room_ids = self._channel_to_room.get(channel_id)
        tenant_id = (
            self._bridge_tenant_id
            if room_ids is None
            else await self._room_tenant(room_ids[0])
        )
        with tenant_scope(tenant_id), self.log_scope(channel_id):
            yield

    @contextmanager
    def _counted_outbound(self, kind: str) -> Iterator[None]:
        """Count one relay out to the platform, time it, and count its failure.

        Placed around the relay call rather than at the top of the handler: a
        handler returns early for a human actor's own echo and for a room with no
        channel mapping, and neither of those is a message anybody sent
        outwards.

        The duration is the platform's round trip, and it is the only place in
        this process where an external API's latency is visible at all. A room
        that feels unresponsive is usually Slack taking two seconds rather than
        anything here being wrong, and without this the two are the same
        picture — a healthy server, relays being counted, and people waiting.

        Only a relay that succeeded is timed. A call that raised took however
        long its own failure took, which is a different distribution living
        under the same name; `switch.bridge.errors` is where that shows. A
        refusal because the channel is gone is left to `_unlinked_if_gone`,
        which counts it only when the channel turns out not to be gone.
        """
        metrics().increment(
            BRIDGE_EVENTS_OUT,
            {"bridge": "collaboration", "platform": self._bridge_type, "kind": kind},
        )
        started = time.perf_counter()
        try:
            yield
        except Exception as exc:
            if not refused_as_gone(self._adapter, exc):
                self._count_outbound_error(exc)
            raise
        metrics().observe(
            BRIDGE_CALL_DURATION,
            {"bridge": "collaboration", "platform": self._bridge_type, "kind": kind},
            (time.perf_counter() - started) * 1000.0,
        )

    def _count_outbound_error(self, exc: BaseException) -> None:
        metrics().increment(
            BRIDGE_ERRORS,
            {
                "bridge": "collaboration",
                "platform": self._bridge_type,
                "bridge_name": self._bridge_display_name,
                "direction": "outbound",
                "kind": classify_bridge_error(exc, type(self._adapter)),
            },
        )

    @contextlib.asynccontextmanager
    async def _inbound_slot(self, kind: str) -> AsyncIterator[None]:
        """One of the bridge's `MEMBERSHIP_EVENTS_AT_ONCE` slots for a
        membership event; none for any other kind, or for a membership event
        handled from inside another's."""
        if kind not in _MEMBERSHIP_EVENTS or _HANDLING_MEMBERSHIP.get():
            yield
            return
        async with self._membership_slots:
            token = _HANDLING_MEMBERSHIP.set(True)
            try:
                yield
            finally:
                _HANDLING_MEMBERSHIP.reset(token)

    def _traced(
        self, kind: str, handler: Callable[[_InboundEventT], Awaitable[object]]
    ) -> Callable[[_InboundEventT], Awaitable[None]]:
        """Give each inbound platform event its own id in the logs, count it,
        and bind the tenant the event belongs to.

        An event fans out across room lookup, identity provisioning and the
        transport, so without this the lines from two events arriving at once
        cannot be told apart. Applied where the adapter is wired up rather than
        inside each handler, so every inbound path gets it — and the same
        choke point is where the tenant is bound, so a handler needs no
        session-opening call site of its own to remember it.

        This is what makes the platform irrelevant. An adapter is free to
        deliver from anywhere: Mattermost's websocket runs on an OS thread and
        hands the coroutine over with `asyncio.run_coroutine_threadsafe`,
        which starts it in an *empty* context, while Slack's dispatches from a
        task that inherited whatever created it. Binding here rather than
        relying on what the handler inherits means both arrive at the same
        tenant, so which platform a message came in on stops being able to
        decide where its room lands.

        A channel with no room yet — auto-room-creation, still to come in the
        handler — binds the **bridge's** tenant. There is no room to ask, but
        there is nothing ambient about the answer either: a room this bridge
        creates belongs to the tenant that owns the bridge, and the schema
        agrees (`rooms` keys to `collaboration_bridges` on `tenant_id`).
        """

        async def traced(event: _InboundEventT) -> None:
            event_id = uuid.uuid4().hex[:16]
            with (
                log_context(request_id=f"{self._bridge_type}-{event_id}"),
                self.log_scope(event.channel_id),
                attributed("messaging_app", person=None),
            ):
                metrics().increment(
                    BRIDGE_EVENTS_IN,
                    {
                        "bridge": "collaboration",
                        "platform": self._bridge_type,
                        "event": kind,
                    },
                )
                async with self._inbound_slot(kind):
                    room_ids = (
                        None
                        if event.channel_id is None
                        else self._channel_to_room.get(event.channel_id)
                    )
                    tenant_id = (
                        self._bridge_tenant_id
                        if room_ids is None
                        else await self._room_tenant(room_ids[0])
                    )
                    # `room_ids` is (Switch room id, transport room id); the log
                    # field is the first. None until the mapping exists, which is
                    # the honest reading for a channel whose room the handler is
                    # about to create.
                    room_id = room_ids[0] if room_ids else None
                    with tenant_scope(tenant_id), log_context(room_id=room_id):
                        try:
                            await handler(event)
                        except Exception as exc:
                            # Counted and logged here, then re-raised unchanged:
                            # whoever handles it above still does. An inbound
                            # handler that fails is a message a person sent and
                            # nobody received, which is invisible from the
                            # platform's side (one WARN, ids and the error's type
                            # only, never the message or the error text).
                            logger.warning(
                                "[BRIDGE-IN] hand-in failed: platform=%s event=%s "
                                "channel=%s post=%s error=%s",
                                _log_platform(self),
                                kind,
                                _log_id(event.channel_id),
                                _log_id(getattr(event, "message_ref", None)),
                                type(exc).__name__,
                            )
                            metrics().increment(
                                BRIDGE_ERRORS,
                                {
                                    "bridge": "collaboration",
                                    "platform": self._bridge_type,
                                    "bridge_name": self._bridge_display_name,
                                    "direction": "inbound",
                                    "kind": classify_bridge_error(
                                        exc, type(self._adapter)
                                    ),
                                },
                            )
                            raise

        return traced

    async def start(self) -> None:
        try:
            await self._start()
        except BaseException:
            await self._drop_read_back()
            raise

    async def _start(self) -> None:
        await self._load_channel_map()
        await self._load_existing_human_actors()
        self._adapter.set_linked_member_check(self._is_linked_member)
        self._adapter.set_channel_migration_handler(self._handle_channel_migrated)
        self._adapter.set_channel_type_handler(self._record_channel_type)
        self._adapter.set_channel_rename_handler(self._handle_channel_named)
        self._adapter.set_agent_presentation_resolver(self._agent_presentation)
        self._adapter.set_reaction_handler(
            self._traced("reaction", self._handle_reaction)
        )
        self._adapter.set_post_refused_handler(
            self._traced("post_refused", self._handle_post_refused)
        )
        self._adapter.set_takeback_handlers(
            on_message_deleted=self._traced(
                "message_deleted", self._handle_message_deleted
            ),
            on_message_edited=self._traced(
                "message_edited", self._handle_message_edited
            ),
            on_channel_removed=self._traced(
                "channel_removed", self._handle_channel_removed
            ),
        )
        # A bridge on a shared connection that started before the connection
        # was up is attached later (when it comes up, or on its first event).
        # What reaches the platform at start (provisioning, the connection
        # notices, the member sync) would have failed unattached, so it runs
        # on attach.
        if isinstance(self._adapter, SupportsSharedConnection):
            self._adapter.set_on_attached(self._on_shared_connection_attached)
        # Always, not only where approval cards are drawn: a link prompt's
        # buttons (CHOO-4121) come back this way on every platform with any.
        self._adapter.set_interaction_handler(
            self._traced("interaction", self._hearing(self._handle_inbound_interaction))
        )
        self._adapter.set_secret_answer_handler(
            self._traced("secret_answer", self._handle_secret_answer)
        )
        if self._activity_publisher is not None:
            self._adapter.set_activity_resolver(
                self._activity_publisher.activity_shown_at
            )
        self._adapter.set_user_left_handler(
            self._traced("user_left", self._handle_user_left_channel)
        )
        self._adapter.set_member_sync_hooks(
            bridged_channels=lambda: self._channel_to_room.keys(),
            request_sync=self._resync_members_requested,
        )
        await self._adapter.start(
            on_message=self._traced(
                "message", self._hearing(self._held_for_read_back(self._handle_post))
            ),
            on_command=self._traced(
                "command",
                self._hearing(self._held_for_read_back(self._handle_inbound_command)),
            ),
            on_agent_joined=self._traced(
                "agent_joined", self._handle_agent_joined_channel
            ),
            on_user_joined=self._traced(
                "user_joined", self._handle_user_joined_channel
            ),
            on_app_joined=self._traced("app_joined", self._handle_app_joined_channel),
        )
        # Once the channels and the adapter's callbacks are in place: a shared
        # connection can be listening already, and a read-back before then
        # reads no channel. Live messages wait for it from the takeover on
        # (`read_back_from`), as a platform can deliver while its adapter is
        # still starting (Discord does while it syncs its commands).
        self._start_read_back()
        if self._active:
            await self._ensure_channel_captures()
            if self._activity_publisher is not None:
                self._activity_publisher.start()
        # Deliberately not awaited. Provisioning is one call per agent against
        # the platform, and a rate-limited platform makes that minutes of
        # mostly waiting — which would hold up the bridge coming online, and
        # with it every other bridge behind it at startup and any request that
        # restarts one. Messages do not depend on it: an agent is addressable
        # by name whether or not its platform identity exists yet. Every
        # process provisions, the adapter deciding how much a quiet one needs.
        # Not yet on a shared connection that is not attached: every agent's
        # call would fail, and attaching provisions them all. Guarded, since
        # an attach while the adapter started may have begun a run already.
        if not self._awaiting_shared_connection():
            self._provision_identities_on_attach()
            self._identities_under_way()
        # Not awaited either: one platform read per channel, and nothing waits
        # on it. Only where the bridge is held: one process is enough.
        if self._active:
            self._channel_type_refresh_task = asyncio.create_task(
                self._run_channel_type_refresh()
            )
            # Both reach the platform, so a bridge waiting for its shared
            # connection runs them once it is attached instead.
            if not self._awaiting_shared_connection():
                self._start_platform_sweeps()

    def _start_platform_sweeps(self) -> None:
        """Where the bridge is held: tell the channels whose notice failed to
        post when they were bound, and line rooms up with the people who
        joined or left while the bridge was down, or before Switch was in the
        channel at all, who are only found by asking. Not a second notice run
        beside one still going: an attach can land while the adapter starts,
        before `start` asks for its own."""
        if not self._active:
            return
        if self._connection_notice_task is None or self._connection_notice_task.done():
            self._connection_notice_task = asyncio.create_task(
                self._run_connection_notices()
            )
        self._sync_members_soon(None)

    def read_back_from(self, since: datetime) -> None:
        """Read back what was said in the bridge's channels while no process
        listened, which was since `since` (`SupportsReadBack`). Set before
        `start`, by the process taking the bridge over. Live messages wait
        from now until it is done."""
        if not self._active or not isinstance(self._adapter, SupportsReadBack):
            return
        self._read_back_owed = since
        self._read_back_done = asyncio.Event()
        self._identities_begun = asyncio.Event()

    def _start_read_back(self) -> None:
        """In the background, once: a channel's history is a platform call,
        and the bridge is online without it."""
        since = self._read_back_owed
        if since is None or self._read_back_task is not None:
            return
        self._read_back_task = asyncio.create_task(self._read_back(since))

    def _identities_under_way(self) -> None:
        if self._identities_begun is not None:
            self._identities_begun.set()

    async def _read_back(self, since: datetime) -> None:
        """Once the platform's live events reach the bridge, so whatever is
        said after the read arrives live; first its agents' identities, where
        those are what listens. Cancelled, by a stop, it leaves the messages
        it holds to the read-back the stop makes."""
        assert isinstance(self._adapter, SupportsReadBack)
        if self._adapter.listens_through_agent_identities:
            assert self._identities_begun is not None
            await self._identities_begun.wait()
            identities = self._identity_task
            if identities is not None and not identities.done():
                await asyncio.wait({identities})
        if not await self._until_listening(self._adapter):
            self._read_back_owed = None
            logger.warning(
                "Bridge %s's platform events did not reach it within %s, so it "
                "reads nothing back; anything said while no process listened, "
                "since %s, %s",
                self._bridge_id,
                BACKLOG_MAX_AGE,
                since.isoformat(),
                self._unread(),
            )
            self._let_held_go()
            return
        listening_from = datetime.now(UTC)
        await self._read_back_now(since)
        self._let_held_go()
        await self._read_back_once_settled(listening_from)

    async def _read_back_once_settled(self, listening_from: datetime) -> None:
        """Once more, `listening_settles_seconds` after the platform's events
        began to reach the bridge, for what it said in between and did not yet
        deliver. Live messages do not wait for this one: what it finds was
        missed, and anything it reads twice is written once."""
        settles = self._adapter.listening_settles_seconds
        if settles <= 0:
            return
        await asyncio.sleep(settles)
        await self._read_back_now(listening_from, margin=_SETTLING_MARGIN)

    def _unread(self) -> str:
        """What becomes of what was said while no process listened and is not
        read back."""
        if self._adapter.sends_missed_events_again:
            return "arrives late, when the platform sends it again"
        return "is lost"

    async def _read_back_now(
        self, since: datetime, *, margin: timedelta = _READ_BACK_MARGIN
    ) -> None:
        """From `margin` before `since`, for what the last holder may have
        missed as it stopped, and at most `BACKLOG_MAX_AGE` back: older than
        that is no longer being waited for."""
        assert isinstance(self._adapter, SupportsReadBack)
        start = max(since - margin, datetime.now(UTC) - BACKLOG_MAX_AGE)
        reading = _READING_BACK.set(True)
        with tenant_scope(self._bridge_tenant_id), self.log_scope():
            try:
                handed = await self._adapter.read_back(
                    start, sorted(self._channel_to_room)
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Could not read back what was said in bridge %s's channels "
                    "since %s, while no process listened; anything said then %s",
                    self._bridge_id,
                    start.isoformat(),
                    self._unread(),
                    exc_info=True,
                )
                return
            finally:
                _READING_BACK.reset(reading)
            self._read_back_owed = None
            if handed:
                logger.info(
                    "Read back %d message(s) said in bridge %s's channels since %s",
                    handed,
                    self._bridge_id,
                    start.isoformat(),
                )

    async def _until_listening(self, adapter: SupportsReadBack) -> bool:
        """Whether the platform's live events reach the adapter, waiting for
        them up to `BACKLOG_MAX_AGE`, past which nothing read back would
        still be waited for; said once if they take longer than
        `_READ_BACK_WAIT_SECONDS`."""
        waited_from = time.monotonic()
        said = False
        while not adapter.listening():
            waited = time.monotonic() - waited_from
            if waited >= BACKLOG_MAX_AGE.total_seconds():
                return False
            if not said and waited >= _READ_BACK_WAIT_SECONDS:
                said = True
                logger.warning(
                    "Bridge %s's platform events have not reached it after "
                    "%.0fs; it reads back what was said while no process "
                    "listened once they do",
                    self._bridge_id,
                    _READ_BACK_WAIT_SECONDS,
                )
            await asyncio.sleep(_READ_BACK_POLL_SECONDS)
        return True

    def _let_held_go(self) -> None:
        if self._read_back_done is not None:
            self._read_back_done.set()

    async def _drop_read_back(self) -> None:
        """The bridge did not start: nothing reads back here, and nothing
        waits for it."""
        task, self._read_back_task = self._read_back_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._let_held_go()

    async def _read_back_before_stopping(self) -> None:
        """A bridge let go of before its read-back ran reads back now, within
        `_READ_BACK_ON_STOP_SECONDS`: the next holder reads back only from
        when this one let go. Then the messages it held go."""
        owed, self._read_back_owed = self._read_back_owed, None
        try:
            if owed is not None and isinstance(self._adapter, SupportsReadBack):
                async with asyncio.timeout(_READ_BACK_ON_STOP_SECONDS):
                    await self._read_back_now(owed)
        except TimeoutError:
            logger.warning(
                "Bridge %s was let go of before it read back what was said "
                "since %s, and reading it back as it stopped took longer than "
                "%.0fs; what it did not reach %s",
                self._bridge_id,
                owed.isoformat() if owed is not None else "",
                _READ_BACK_ON_STOP_SECONDS,
                self._unread(),
            )
        finally:
            self._let_held_go()

    def _hearing(
        self, handle: Callable[[_InboundEventT], Awaitable[object]]
    ) -> Callable[[_InboundEventT], Awaitable[object]]:
        """`handle`, noting first that someone wrote in the event's channel
        (`_heard_from`)."""

        async def hearing(event: _InboundEventT) -> object:
            if event.channel_id is not None:
                self._heard_from(event.channel_id)
            return await handle(event)

        return hearing

    def _held_for_read_back(
        self, handle: Callable[[_InboundEventT], Awaitable[object]]
    ) -> Callable[[_InboundEventT], Awaitable[object]]:
        """`handle`, waiting first for the read-back under way, if any: it is
        what the platform delivers as it arrives."""

        async def held(event: _InboundEventT) -> object:
            await self._after_read_back()
            return await handle(event)

        return held

    async def _after_read_back(self) -> None:
        """A message arriving live while the bridge reads back what was said
        before it waits for that, up to `_READ_BACK_HOLD_SECONDS`, so it lands
        after it in the room."""
        done = self._read_back_done
        if done is None or done.is_set() or _READING_BACK.get():
            return
        try:
            await asyncio.wait_for(done.wait(), _READ_BACK_HOLD_SECONDS)
        except TimeoutError:
            logger.warning(
                "Bridge %s is still reading back after %.0fs; handing on a live "
                "message before what it has not read yet",
                self._bridge_id,
                _READ_BACK_HOLD_SECONDS,
            )

    @property
    def active(self) -> bool:
        """Whether this process holds the bridge and listens for it."""
        return self._active

    def agents_changed(self, client_ids: Collection[str] | None = None) -> None:
        """Agents were registered, renamed or deleted in this bridge's tenant,
        maybe by another process: give the new ones their platform identities
        here and let go of the deleted ones'. Only the agents of `client_ids`
        are read again, or every agent when None. A run already going reads
        them once it is done, in case it read them before the change."""
        if client_ids is None or self._agent_view is None:
            self._identities_stale = True
        else:
            self._identities_owed.update(client_ids)
        if not self._awaiting_shared_connection():
            self._start_identity_run()

    def _awaiting_shared_connection(self) -> bool:
        """Whether the bridge waits to be attached to its platform's shared
        connection, which runs what start skipped once it is."""
        return (
            isinstance(self._adapter, SupportsSharedConnection)
            and self._adapter.awaiting_shared_connection()
        )

    async def stop(self) -> None:
        try:
            if self._activity_publisher is not None:
                await self._activity_publisher.stop()
        finally:
            # Closed whatever the publisher raised: the bridge's lease is let
            # go of once this returns or raises, and the next holder's
            # platform connection must not run beside this one.
            if self._identity_task and not self._identity_task.done():
                self._identity_task.cancel()
            self._identity_task = None
            if (
                self._channel_type_refresh_task
                and not self._channel_type_refresh_task.done()
            ):
                self._channel_type_refresh_task.cancel()
            self._channel_type_refresh_task = None
            if self._connection_notice_task and not self._connection_notice_task.done():
                self._connection_notice_task.cancel()
            self._connection_notice_task = None
            for task in list(self._member_sync_tasks):
                task.cancel()
            self._member_sync_tasks.clear()
            reading, self._read_back_task = self._read_back_task, None
            try:
                if reading is not None and not reading.done():
                    reading.cancel()
                    await asyncio.gather(reading, return_exceptions=True)
                await self._read_back_before_stopping()
            finally:
                await self._adapter.stop()

    # ── Startup loading ──────────────────────────────────────────────────────

    async def _load_channel_map(self) -> None:
        stamp = self._next_mapping_stamp()
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            rooms = await self._room_store.get_by_bridge(session, self._bridge_id)
        self._reloaded_stamp = max(self._reloaded_stamp, stamp)
        for room in rooms:
            if room.external_channel_id:
                self._map_as_read(
                    stamp,
                    room.id,
                    room.transport_room_id,
                    room.external_channel_id,
                    room.tenant_id,
                )

    async def _room_tenant(self, room_id: str) -> str:
        """The tenant `room_id` belongs to, resolved and cached.

        Cached by room id rather than assumed to be this bridge's own tenant:
        nothing here relies on a bridge never carrying rooms in more than one
        tenant, only on a given room's tenant never changing once it exists —
        the same invariant `_channel_to_room` already relies on for the
        channel mapping.

        A miss should not happen — `add_room_mapping` fills the tenant along
        with the channel mapping, and this is only ever asked about a room
        that has one — but if it does, the answer comes from the exemption
        (`db/tenant_lookup.py`) rather than from a read of the row. Asking
        "which tenant is this room in" while a tenant is bound would either
        confirm the guess or return nothing, and the second reads as "no such
        room" for a room that exists in another tenant. The whole point of
        resolving is that the answer is not known yet.

        This is the shape the exemption is for. The fallback needed one field
        of one row, and the field was the tenant; it now reads no row at all.
        """
        cached = self._room_tenants.get(room_id)
        if cached is not None:
            return cached
        tenant_id = await tenant_of_room(self._session_factory, room_id)
        if tenant_id is None:
            raise ValueError(f"Room not found: {room_id}")
        self._room_tenants[room_id] = tenant_id
        return tenant_id

    async def _load_existing_human_actors(self) -> None:
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            users = await self._external_user_store.get_by_bridge(
                session, self._bridge_id
            )
            client_records = {
                client.id: client
                for client in await self._client_store.get_many(
                    session,
                    self._bridge_tenant_id,
                    {user.client_id for user in users},
                )
            }

        self._adapter.prime_mention_targets(
            {user.external_username: user.external_user_id for user in users}
        )

        for user in users:
            self._human_actors[user.external_user_id] = user.client_id

            client = self._client_lifecycle.get(user.client_id)
            if client is None:
                record = client_records.get(user.client_id)
                if record:
                    client = self._client_lifecycle.start_client(record)

            if client:
                self._human_user_ids.add(client.transport_user_id)

    def _on_shared_connection_attached(self) -> None:
        """A shared connection attached: what waited for it can run now."""
        self._provision_identities_on_attach()
        self._identities_under_way()
        self._start_platform_sweeps()

    def _provision_identities_on_attach(self) -> None:
        """Run identity provisioning when a shared connection attaches.

        A shared bridge started before the connection was up skipped the
        start-time run, as it had no connection yet. Attaching gives it one,
        so provision now — a fresh background task, not awaited, for the same
        reason `start` gives. `start` and `agents_changed` begin their runs
        here too, for the guard below.

        Guarded against overwriting a still-running task. A run spends most
        of its life in the agent read (`_create_agent_identities` awaits
        `get_all` before the per-agent loop), and an attach can land while the
        adapter is starting, before `start` asks for its own run, so a second
        call during a run must not spawn a second provisioner: two concurrent
        `create_agent_identity` calls can double a role through its
        check-then-create window, and overwriting the handle would orphan the
        task `stop` cancels. A run still going reaches the per-agent loop
        against the connection as it is by then; one that has finished is
        replaced.
        """
        self._identities_stale = True
        self._start_identity_run()

    def _start_identity_run(self) -> None:
        if self._identity_task is not None and not self._identity_task.done():
            return
        self._identity_task = asyncio.create_task(self._run_agent_identities())

    async def _run_agent_identities(self) -> None:
        """Wrapper for the background provisioning task.

        A bare create_task swallows whatever the coroutine raises, so anything
        escaping the per-agent handling below would vanish without trace.
        Cancellation is ordinary shutdown and says so quietly.

        `no_tenant` for the same reason the bridge's own task does it: this is
        a task, and a task keeps whatever context created it. The work inside
        binds the bridge's tenant for itself."""
        with no_tenant(), self.log_scope():
            await self._run_agent_identities_unbound()

    async def _run_agent_identities_unbound(self) -> None:
        try:
            while True:
                if self._identities_stale:
                    self._identities_stale = False
                    self._identities_owed = set()
                    await self._create_agent_identities()
                elif self._identities_owed:
                    owed, self._identities_owed = self._identities_owed, set()
                    try:
                        await self._update_agent_identities(owed)
                    except BaseException:
                        # Read again by the next run, whatever starts it.
                        self._identities_owed |= owed
                        raise
                else:
                    break
        except asyncio.CancelledError:
            logger.info(
                "%s identity provisioning cancelled before finishing",
                self._bridge_type,
            )
            raise
        except Exception:
            logger.exception(
                "%s identity provisioning stopped unexpectedly", self._bridge_type
            )

    async def _create_agent_identities(self) -> None:
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            agents = await self._agent_store.get_all(session)
        current = {agent.id: agent_identity(agent) for agent in agents}
        self._agent_view = current
        self._agent_of_client = {agent.client_id: agent.id for agent in agents}
        await self._sync_agent_identities(current, sorted(self._provisioned_agents))

    async def _update_agent_identities(self, client_ids: set[str]) -> None:
        """`_create_agent_identities` for the agents of `client_ids` only:
        their rows are read and the rest of the tenant's agents are taken as
        this copy last read them, which with thousands of agents is the
        difference between reading one row per change and every row."""
        if self._agent_view is None:
            await self._create_agent_identities()
            return
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            agents = await self._agent_store.get_by_client_ids(
                session, sorted(client_ids)
            )
        found = {agent.client_id: agent for agent in agents}
        view = self._agent_view
        changed: set[str] = set()
        for client_id in client_ids:
            agent = found.get(client_id)
            known = self._agent_of_client.pop(client_id, None)
            if known is not None:
                view.pop(known, None)
                changed.add(known)
            if agent is not None:
                self._agent_of_client[client_id] = agent.id
                view[agent.id] = agent_identity(agent)
                changed.add(agent.id)
        await self._sync_agent_identities(
            view, sorted(changed & self._provisioned_agents.keys())
        )

    async def _sync_agent_identities(
        self, current: dict[str, AgentIdentity], compared: list[str]
    ) -> None:
        """Bring the platform in line with `current`, the tenant's agents:
        the agents of `compared` this copy gave an identity to are renamed,
        relabelled or let go of to match it, then every agent's identity is
        provisioned. A quiet copy of a bridge whose platform identities only
        the holder keeps (`provisions_identities_when_quiet`) changes nothing
        there and only reads them, so it can resolve a mention of an agent."""
        if not self._active and not self._adapter.provisions_identities_when_quiet:
            try:
                await self._adapter.learn_agent_identities(list(current.values()))
            except Exception:
                logger.exception(
                    "Failed to read the %s identities of the tenant's agents",
                    self._bridge_type,
                )
            return
        # Deleted, renamed or relabelled since the last run here, wherever that
        # was served: a change served by another process reaches this copy of
        # the bridge only through a re-read.
        for agent_id in compared:
            before = self._provisioned_agents[agent_id]
            after = current.get(agent_id)
            try:
                if after is None:
                    await self._adapter.remove_agent_identity(before)
                elif after.name != before.name:
                    await self._adapter.rename_agent_identity(before.name, after)
                elif after != before:
                    await self._adapter.update_agent_identity(after)
            except Exception:
                logger.exception(
                    "Failed to bring the %s identity of agent %s up to date",
                    self._bridge_type,
                    before.name,
                )
            if after is None:
                del self._provisioned_agents[agent_id]

        failures = await self._adapter.sync_agent_identities(list(current.values()))
        failed = {name for name, _ in failures}
        any_new = False
        for name, exc in failures:
            # A refusal that needs a person (a handle taken in the workspace)
            # comes back on every bridge start: a warning the first time this
            # process sees it, debug after that.
            seen = (self._bridge_id, name, str(exc))
            first = seen not in _IDENTITY_FAILURES_SEEN
            if first:
                any_new = True
                if len(_IDENTITY_FAILURES_SEEN) >= _IDENTITY_FAILURES_SEEN_MAX:
                    _IDENTITY_FAILURES_SEEN.clear()
                _IDENTITY_FAILURES_SEEN.add(seen)
            logger.log(
                logging.WARNING if first else logging.DEBUG,
                "Failed to provision %s identity for agent %s: %s",
                self._bridge_type,
                name,
                exc,
                exc_info=exc if first else None,
            )
        for identity in current.values():
            if identity.name not in failed:
                self._provisioned_agents[identity.agent_id] = identity

        # Counts calls that returned, not identities that now exist: an adapter
        # that cannot provision at all reports that itself. Reporting the agent
        # count regardless of failures would read as success on a run where
        # every one of them failed.
        if failures:
            logger.log(
                logging.WARNING if any_new else logging.INFO,
                "Provisioned %s identities for %d agents; %d failed",
                self._bridge_type,
                len(current),
                len(failures),
            )
        else:
            logger.info(
                "Provisioned %s identities for %d agents",
                self._bridge_type,
                len(current),
            )

    async def _ensure_channel_captures(self) -> None:
        """Ask the adapter to (re)establish server-side message capture for this
        bridge's channels. Runs on startup so capture self-heals after a restart
        or a notification-URL change (e.g. a rotated tunnel). A no-op for
        adapters that don't use expiring subscriptions."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            rooms = await self._room_store.get_by_bridge(session, self._bridge_id)
        channels: list[tuple[str, str]] = []
        for room in rooms:
            if room.external_channel_id and room.channel_type:
                channels.append((room.external_channel_id, room.channel_type))
        if channels:
            await self._adapter.ensure_channel_subscriptions(channels)

    async def _run_channel_type_refresh(self) -> None:
        """Wrapper for the background channel-type refresh; see
        `_run_agent_identities` for why it exists and unbinds the tenant."""
        with no_tenant(), self.log_scope():
            try:
                await self._refresh_channel_types()
            except asyncio.CancelledError:
                logger.info(
                    "%s channel type refresh cancelled before finishing",
                    self._bridge_type,
                )
                raise
            except Exception:
                logger.exception(
                    "%s channel type refresh stopped unexpectedly", self._bridge_type
                )

    async def announce_connection(self, channel_id: str) -> bool:
        """Tell `channel_id` it is connected to Switch, unless it was told:
        True when this call posted the notice, False when it had been told.

        Called once a room bound to the channel has committed. Posted as the
        bridge itself and recorded in the same transaction, so a notice that
        did not post is not recorded and stays owed: to the next bind of the
        channel, or the sweep when the bridge next starts here. Raises when it
        did not post (`ConnectionNoticeNotPosted` when the platform took no
        post); the caller decides whether that may stop it.
        """
        # A session of its own, never one lent to the caller: this one is
        # committed or rolled back on what the platform answers.
        with tenant_scope(self._bridge_tenant_id):
            async with self._session_factory() as session:
                return await self._post_connection_notice(session, channel_id)

    async def _post_connection_notice(
        self, session: AsyncSession, channel_id: str
    ) -> bool:
        if not await self._channel_connection_notice_store.claim(
            session, self._bridge_id, channel_id
        ):
            return False
        posted = await self._adapter.admin_message(channel_id, CONNECTION_NOTICE)
        if posted is None:
            await session.rollback()
            raise ConnectionNoticeNotPosted(
                f"{self._bridge_type} took no post of the connection notice "
                f"in channel {channel_id}"
            )
        await session.commit()
        return True

    async def _run_connection_notices(self) -> None:
        """Tell every channel of this bridge still owed the connection
        notice; see `_run_agent_identities` for why it unbinds the tenant."""
        with no_tenant(), self.log_scope():
            try:
                async with tenant_session(
                    self._session_factory, self._bridge_tenant_id
                ) as session:
                    owed = await self._channel_connection_notice_store.unannounced_channels(
                        session, self._bridge_id
                    )
                if not owed:
                    return
                logger.info(
                    "%s bridge %s: telling %d channel(s) they are connected to "
                    "Switch, one every %ss",
                    self._bridge_type,
                    self._bridge_id,
                    len(owed),
                    CONNECTION_NOTICE_SPACING_SECONDS,
                )
                told = 0
                for index, channel_id in enumerate(owed):
                    if index:
                        await asyncio.sleep(CONNECTION_NOTICE_SPACING_SECONDS)
                    try:
                        told += await self.announce_connection(channel_id)
                    except Exception:
                        logger.warning(
                            "Could not tell %s channel %s that it is connected "
                            "to Switch; trying again at the next start",
                            self._bridge_type,
                            channel_id,
                            exc_info=True,
                        )
                logger.info(
                    "%s bridge %s: told %d of %d channel(s) they are connected "
                    "to Switch; the rest are tried again at the next start",
                    self._bridge_type,
                    self._bridge_id,
                    told,
                    len(owed),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "%s could not read which channels are owed the connection notice",
                    self._bridge_type,
                )

    async def _refresh_channel_types(self) -> None:
        """Have the adapter re-read the type of every channel this bridge's
        live rooms are bound to, so quiet channels are corrected too."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            rooms = await self._room_store.get_by_bridge(session, self._bridge_id)
        channel_ids = sorted(
            {
                room.external_channel_id
                for room in rooms
                if room.external_channel_id
                and room.archived_at is None
                and room.channel_type in ("channel_public", "channel_private")
            }
        )
        if channel_ids:
            await self._adapter.refresh_channel_types(channel_ids)

    #: The most people one pass adds to one room. A channel bigger than this
    #: (a large workspace's #general) is lined up in part, and the rest count
    #: as in the room once they speak, as before.
    MEMBER_SYNC_MAX_ADDS = 500
    #: Seconds between channels in one pass, so a start over many rooms does
    #: not crowd out the bot's other calls to its platform.
    MEMBER_SYNC_PAUSE = 2.0
    #: Seconds a pass waits to read the bridge's channels again after a read
    #: failed.
    MEMBER_SYNC_RETRY = 30.0

    def _resync_members_requested(self, channel_ids: list[str]) -> None:
        """The adapter saw something change who is in these channels (a
        permission change on Discord): line their rooms up again, where this
        process holds the bridge."""
        if self._active:
            self._sync_members_soon(channel_ids)

    def _sync_members_soon(self, channel_ids: list[str] | None) -> None:
        """Line rooms up with their channels' members in the background: the
        channels given, or every live room's when None. One run per bridge
        works through them one channel at a time, the channels given ahead of
        what is left of a pass over every room, so the app added to a hundred
        channels at once syncs them one after another, not a hundred runs side
        by side, and a channel it was just added to is not left waiting behind
        a whole pass. Nothing waits on it; `stop` cancels it."""
        if channel_ids is None:
            self._member_sync_everything = True
        else:
            self._member_sync_pending.update(dict.fromkeys(channel_ids))
        if self._member_sync_running:
            return
        self._member_sync_running = True
        task = asyncio.create_task(self._run_member_sync())
        self._member_sync_tasks.add(task)
        task.add_done_callback(self._member_sync_tasks.discard)

    async def _run_member_sync(self) -> None:
        """Wrapper for the background member sync; see `_run_agent_identities`
        for why it exists and unbinds the tenant. One channel failing does not
        stop the rest."""
        with no_tenant(), self.log_scope():
            try:
                rest: list[str] = []
                paused = False
                while True:
                    if self._member_sync_pending:
                        channel_id = next(iter(self._member_sync_pending))
                        del self._member_sync_pending[channel_id]
                        if channel_id in rest:
                            rest.remove(channel_id)
                    elif self._member_sync_everything:
                        try:
                            rest = await self._live_channel_ids()
                        except Exception:
                            logger.exception(
                                "Could not read which %s channels to line up with "
                                "their rooms; trying again in %.0fs",
                                self._bridge_type,
                                self.MEMBER_SYNC_RETRY,
                            )
                            await asyncio.sleep(self.MEMBER_SYNC_RETRY)
                            continue
                        self._member_sync_everything = False
                        continue
                    elif rest:
                        channel_id = rest.pop(0)
                    else:
                        return
                    if paused:
                        # Spread over time: each channel is platform calls the
                        # bot's replies are waiting behind.
                        await asyncio.sleep(self.MEMBER_SYNC_PAUSE)
                    paused = True
                    async with self._channel_scope(channel_id):
                        try:
                            await self.sync_channel_members(channel_id)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception(
                                "Could not line up %s channel %s's members with "
                                "its room",
                                self._bridge_type,
                                channel_id,
                            )
            except asyncio.CancelledError:
                logger.info(
                    "%s member sync cancelled before finishing", self._bridge_type
                )
                raise
            finally:
                self._member_sync_running = False

    async def _live_channel_ids(self) -> list[str]:
        """The channels of the bridge's rooms that are not archived."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            rooms = await self._room_store.get_by_bridge(session, self._bridge_id)
        return sorted(
            {
                room.external_channel_id
                for room in rooms
                if room.external_channel_id and room.archived_at is None
            }
        )

    async def sync_channel_members(self, channel_id: str) -> None:
        """Make a channel's room hold the people its platform says are in it.

        Anyone in the channel and not in the room is added, as they would be
        on speaking. Anyone in the room and no longer in the channel is taken
        out, but only on a listing the adapter says is complete and that names
        someone: a page that failed, or an empty answer from a bot that lost
        sight of the channel, would otherwise empty the room. A platform that
        cannot list members (Telegram) is left to its leave events.

        Agents are never touched: they are not people, and the adapter leaves
        them out of the listing.
        """
        room_ids = self._channel_to_room.get(channel_id)
        if room_ids is None:
            return
        room_id, transport_room_id = room_ids
        tenant_id = await self._room_tenant(room_id)
        # Who the room holds is read before the platform is asked: someone who
        # joins while the listing runs (Slack pages slowly) is added to the
        # room by their join, and is missing from the listing. Read after it,
        # they would be taken for gone and removed while still in the channel.
        with tenant_scope(tenant_id):
            async with tenant_session(self._session_factory, tenant_id) as session:
                present = {
                    person.external_user_id
                    for person in await self._external_user_store.get_by_room(
                        session, room_id
                    )
                    if person.bridge_id == self._bridge_id
                }
        listing = await self._adapter.list_channel_members(
            channel_id, known_people=self._human_actors.keys()
        )
        if listing is None:
            await self._sync_by_asking(channel_id, room_id, tenant_id)
            return
        with tenant_scope(tenant_id):
            joining = [
                (external_user_id, name)
                for external_user_id, name in listing.members.items()
                if external_user_id not in present
            ]
            if len(joining) > self.MEMBER_SYNC_MAX_ADDS:
                logger.warning(
                    "%s channel %s has %d people not yet in room %s; adding the "
                    "first %d",
                    self._bridge_type,
                    channel_id,
                    len(joining),
                    room_id,
                    self.MEMBER_SYNC_MAX_ADDS,
                )
                joining = joining[: self.MEMBER_SYNC_MAX_ADDS]
            added = 0
            for external_user_id, name in joining:
                # An empty name is someone the adapter knew as a person from
                # `known_people`: their identity exists, so no name is needed,
                # unless it was erased in another process, when it is dropped
                # and not made again.
                if not name and external_user_id not in self._human_actors:
                    continue
                if name and await self._is_registered_agent(name):
                    continue
                # Found already in the channel, not arriving now: history
                # says they are here, and no agent is woken for each one.
                if await self._ensure_human_in_room(
                    external_user_id=external_user_id,
                    external_username=name,
                    room_id=room_id,
                    transport_room_id=transport_room_id,
                    quiet=True,
                ):
                    added += 1
            gone: list[str] = []
            if listing.complete and listing.members:
                gone = sorted(present - set(listing.members))
                if gone:
                    await self._room_service.remove_people_from_room(room_id, gone)
        if added or gone:
            logger.info(
                "Lined up room %s with %s channel %s: %d added, %d removed",
                room_id,
                self._bridge_type,
                channel_id,
                added,
                len(gone),
            )

    async def _sync_by_asking(
        self, channel_id: str, room_id: str, tenant_id: str
    ) -> None:
        """For a platform that cannot list a channel's members: ask about each
        person in the room, and take out those the platform says are gone
        (Telegram). Nobody is added, as the platform cannot say who else is
        there."""
        with tenant_scope(tenant_id):
            async with tenant_session(self._session_factory, tenant_id) as session:
                present = sorted(
                    {
                        person.external_user_id
                        for person in await self._external_user_store.get_by_room(
                            session, room_id
                        )
                        if person.bridge_id == self._bridge_id
                    }
                )
            if not present:
                return
            gone = await self._adapter.members_gone(channel_id, present)
            if gone:
                await self._room_service.remove_people_from_room(room_id, sorted(gone))
                logger.info(
                    "Took %d people who left %s channel %s out of room %s",
                    len(gone),
                    self._bridge_type,
                    channel_id,
                    room_id,
                )

    async def _record_channel_type(
        self, channel_id: str, channel_type: ChannelType
    ) -> None:
        """Correct rooms bound to a channel whose saved privacy the platform
        contradicts. It matters beyond the label: moving a room to another
        bridge keeps its saved type, so a private room saved as public would
        get a public channel there."""
        if channel_type not in ("channel_public", "channel_private"):
            return
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            corrected = await self._room_store.correct_channel_type(
                session,
                bridge_id=self._bridge_id,
                external_channel_id=channel_id,
                channel_type=channel_type,
            )
            await session.commit()
        for room_id in corrected:
            logger.warning(
                "Room %s was saved with the wrong privacy; %s reports its "
                "channel %s as %s, and the room now says so",
                room_id,
                self._bridge_type,
                channel_id,
                channel_type,
            )

    async def _handle_channel_named(
        self, channel_id: str, old_name: str, new_name: str
    ) -> None:
        """The platform reports this channel's name (renamed from `old_name`,
        empty when the platform did not say, or unchanged). The room linked to
        it follows when it is named after the channel (`NAME_SOURCE_KEY`
        "channel" or "created"), or, from before that was kept, while its name
        still matches the channel's old one (`RoomStore.follow_channel_name`).
        Any other room keeps its name, and the channel's is recorded for
        whoever wants to take it (`/rooms/{id}/sync-name`)."""
        with tenant_scope(self._bridge_tenant_id):
            async with tenant_session(
                self._session_factory, self._bridge_tenant_id
            ) as session:
                room = await self._room_store.get_by_external_channel(
                    session, bridge_id=self._bridge_id, external_channel_id=channel_id
                )
            if room is None:
                return
            if await self._room_service.follow_channel_name(
                room.id,
                old_name=old_name,
                new_name=new_name,
                bridge_display_name=self._bridge_display_name,
                channel_name_for=self._adapter.channel_name_for,
            ):
                return
            if (room.metadata_ or {}).get(LINKED_CHANNEL_NAME_KEY) != new_name:
                await self._room_service.record_channel_name(room.id, new_name)

    # ── Inbound (platform → room) ───────────────────────────────────────────

    async def _agent_presentation(self, agent_name: str) -> AgentPresentation | None:
        """How an agent is presented — its label and its icon — off one row.

        Installed on the adapter as its presentation resolver. A name matching
        no agent — an alias, or a bot the platform reports that Switch does not
        own — yields None rather than an error, since the caller only wants to
        know whether to override what it already has. Either field being None
        within a hit means the same thing one field down: the agent was given
        no value, and the adapter's default stands.

        Installed on the adapter, so it is called from the adapter's own task
        with nothing bound rather than through `_traced` — hence the explicit
        bind. Agent names are unique per tenant, not globally, so an unscoped
        read here would raise `MultipleResultsFound` the day a second tenant
        has an agent of the same name.
        """
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            agent = await self._agent_store.get_by_name(session, agent_name)
        if agent is None:
            return None
        return AgentPresentation(
            display_name=agent.display_name, icon_url=agent.icon_url
        )

    async def _is_registered_agent(self, name: str) -> bool:
        """Whether `name` is a registered Switch agent. Switch creates each
        bridge bot with username == agent name, so a bridged agent's bot
        account resolves here — letting us keep it out of the external-user
        path while leaving third-party bots and humans alone."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            agent = await self._agent_store.get_by_name(session, name)
        return agent is not None

    async def _remember_lobby_sender(
        self, sender_id: str, sender_name: str
    ) -> BridgeLimitReached | None:
        """Know someone who wrote to the app directly, on a platform with no
        directory, or return the limit that stops it (`BRIDGE_PEOPLE_MAX`).

        There, the only people Switch can offer to link are the ones it has
        seen, and a direct message to the bot (pressing Start on Telegram) is
        the first thing a new person does. Recording them then is what lets
        Console say "Is this you?" before they have joined any group, and lets
        a link code sent in that same chat find their account.
        """
        if self._adapter.supports_directory_search:
            return None
        try:
            await self.ensure_external_user(
                external_user_id=sender_id, external_username=sender_name
            )
        except BridgeLimitReached as reached:
            logger.warning(
                "[BRIDGE-IN] %s wrote to the app directly and was not recorded: %s",
                sender_name,
                reached,
            )
            return reached
        return None

    async def _reply_target(
        self, room_id: str, thread_root_id: str | None, content: str
    ) -> str | None:
        """The agent a reply to one of the app's messages addresses, or None.

        On a platform where a reply answers one message (Telegram), a reply to
        an agent's message is said to that agent, as a mention would be, and
        in a group whose bot sees only replies and commands it is the one way
        to say anything to it. A message that names an agent of the room is
        left to that, and a reply to something no agent posted (a notice, or
        a message Switch never mapped) goes to the room's agent when it has
        exactly one, the rule a mention of the bot follows.
        """
        body = mentionable_text(content)
        async with self._session_factory() as session:
            agents = [
                agent
                for agent in [
                    await self._agent_store.get(session, agent_id)
                    for agent_id in await self._room_store.get_agent_ids(
                        session, room_id
                    )
                ]
                if agent is not None
            ]
            if any(mention_regex(agent.name).search(body) for agent in agents):
                return None
            replied = (
                await self._message_store.get_by_transport_event_id(
                    session, thread_root_id
                )
                if thread_root_id is not None
                else None
            )
        author = next(
            (
                agent
                for agent in agents
                if replied is not None and agent.client_id == replied.sender_client_id
            ),
            None,
        )
        if author is not None:
            return author.name
        return agents[0].name if len(agents) == 1 else None

    async def _attribute_sender(self, sender_id: str, *, from_app: bool) -> None:
        """Report what this message causes as its sender's, for telemetry: as
        the Switch account their chat account is linked to, when one is, and
        by the chat account either way, so someone with no Switch account is
        still one person in the counts. A post the platform marks as an app's
        is no one's."""
        telemetry: TelemetryService | None = getattr(self, "_telemetry", None)
        if telemetry is None or not telemetry.enabled:
            return
        chat_account = (
            None
            if from_app
            else CollaborationCore._counted_chat_account(self, sender_id)
        )
        if chat_account is None:
            bind_sender(None, None)
            return
        bind_sender(
            await CollaborationCore._linked_person(self, sender_id), chat_account
        )

    def _counted_chat_account(self, external_user_id: str) -> str | None:
        """The telemetry key of a chat account on this connection, or None for
        one that is no single person: an account several people post as (a
        Telegram group's anonymous admins, a Slack app, a Mattermost webhook),
        which can never be linked for the same reason."""
        adapter = getattr(self, "_adapter", None)
        if adapter is not None and isinstance(
            adapter.unlinkable_account_reason(external_user_id), str
        ):
            return None
        return chat_account_key(self._bridge_id, external_user_id)

    async def _linked_person(self, external_user_id: str) -> str | None:
        """The Switch account a chat account on this connection is linked to,
        when exactly one has confirmed it, for telemetry; None for an account
        no one, or more than one, has. Kept for `_LINKED_PERSON_TTL_SECONDS`, so
        a busy sender costs one query rather than one a message, and read only
        while reporting."""
        telemetry: TelemetryService | None = getattr(self, "_telemetry", None)
        if telemetry is None or not telemetry.enabled:
            return None
        now = time.monotonic()
        kept = self._linked_people.get(external_user_id)
        if kept is not None and kept[0] > now:
            return kept[1]
        try:
            person = await self._read_linked_person(external_user_id)
        except Exception:
            logger.warning(
                "Could not read whose chat account sent a message; it is "
                "reported as nobody's.",
                exc_info=True,
            )
            return None
        if len(self._linked_people) >= _LINKED_PEOPLE_MAX:
            self._linked_people.clear()
        self._linked_people[external_user_id] = (
            now + _LINKED_PERSON_TTL_SECONDS,
            person,
        )
        return person

    async def _read_linked_person(self, external_user_id: str) -> str | None:
        """The Switch account a chat account on this connection is linked to,
        when exactly one has confirmed it, read now; None for an account no
        one, or more than one, has."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            people = (
                (
                    await session.execute(
                        _confirmed_claims(self._bridge_id, external_user_id).limit(2)
                    )
                )
                .scalars()
                .all()
            )
        return people[0] if len(people) == 1 else None

    async def _member_claimants(self, external_user_id: str) -> list[str]:
        """The members of the bridge's workspace who have confirmed a chat
        account on this connection, read now. Who the account may act as: a
        former member's link counts for nothing here, and doesn't keep a
        current member's from counting."""
        users = UserStore()
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            claimants = (
                (
                    await session.execute(
                        _confirmed_claims(self._bridge_id, external_user_id)
                    )
                )
                .scalars()
                .all()
            )
            return [
                user_id
                for user_id in claimants
                if await users.effective_tenant_role(
                    session, self._bridge_tenant_id, user_id
                )
                is not None
            ]

    async def _linked_member(self, external_user_id: str) -> str | None:
        """The one member of the bridge's workspace who has confirmed a chat
        account on this connection (`_member_claimants`); None for an account
        no member, or more than one, has."""
        members = await self._member_claimants(external_user_id)
        return members[0] if len(members) == 1 else None

    async def _is_linked_member(self, external_user_id: str) -> bool:
        """Whether `external_user_id` is a verified linked member of the
        bridge's workspace: a member who has confirmed that chat account on
        this connection (`_member_claimants`). What the adapter asks through
        `PlatformAdapter.is_linked_member`."""
        return bool(await self._member_claimants(external_user_id))

    async def _room_made_by_a_member(
        self, acting_sender_id: str | None, channel_id: str
    ) -> bool:
        """Whether a new channel may become a room, on a platform whose rooms
        come only through linked members (`rooms_only_for_linked_members`):
        the person whose message, command, join or add it was is a verified
        linked member of the bridge's workspace. Anyone can reach the app
        there, and a stranger's activity makes no room. One that does not is
        counted, and said at info: strangers writing in are routine there."""
        if acting_sender_id is not None and await self._is_linked_member(
            acting_sender_id
        ):
            return True
        metrics().increment(
            MESSAGING_EVENTS_IGNORED,
            {"platform": self._bridge_type, "reason": "not_linked_member"},
        )
        logger.info(
            "[BRIDGE-IN] no room made: platform=%s channel=%s sender=%s "
            "reason=not_linked_member",
            _log_platform(self),
            _log_id(channel_id),
            _log_id(acting_sender_id),
        )
        return False

    async def _senders_buddy(
        self, sender_id: str
    ) -> tuple[str | None, PersonsBuddy | None]:
        """The member of this bridge's workspace the sender's chat account is
        linked to (`_linked_member`), and their switch-buddy there: (None,
        None) for a sender linked to no member, (person, None) for one with
        no buddy. Read now, not from the telemetry cache, so someone who has
        just linked their account or met their buddy is found on their next
        message."""
        person = await self._linked_member(sender_id)
        if person is None:
            return None, None
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            buddy = await buddy_of(session, self._bridge_tenant_id, person)
        return person, buddy

    def _buddy_notice(
        self,
        channel_id: str,
        sender_name: str,
        *,
        linked: bool,
        channel_agents: list[tuple[str, str]] | None,
    ) -> str:
        hint = self._adapter.slash_invite_hint(channel_id)
        invite_command = hint.split(" — ")[0] if hint else "`!invite-agent @agent-name`"
        return _buddy_unavailable_notice(
            sender_name=sender_name,
            platform=getattr(type(self._adapter), "display_name", None) or "chat",
            linked=linked,
            gateway_public_url=self._adapter.gateway_public_url,
            channel_agents=channel_agents,
            invite_command=invite_command,
        )

    async def _buddy_dm_room(self, msg: InboundMessage) -> tuple[str, str] | None:
        """The direct room with the sender's switch-buddy that the app's
        direct chat with them is, made on their first message there. None
        when they have no linked Switch account or no buddy, having told them
        how to get one (`_lobby_notice_due`).

        A room the chat is already linked to is reached only while it is the
        sender's own. It is let go of (`_let_go_of_lobby_room`), so nothing
        more of it reaches the chat either, once its owner is no longer a
        member linked to the chat's account: they unlinked it or left the
        workspace, the chat was linked to the room before it was a lobby, or
        the room is gone. A room whose owner is one of several members linked
        to the account stays, unreached, since its owner may still be the one
        writing."""
        room_ids = self._channel_to_room.get(msg.channel_id)
        if room_ids is not None:
            members = await self._member_claimants(msg.sender_id)
            owner = await self._room_owner(room_ids[0])
            if owner is not None and members == [owner]:
                return room_ids
            if owner not in members:
                await self._let_go_of_lobby_room(msg.channel_id, room_ids)
        person, buddy = await self._senders_buddy(msg.sender_id)
        if buddy is None:
            if await self._lobby_notice_due(msg.sender_id):
                await self._adapter.admin_message(
                    msg.channel_id,
                    self._buddy_notice(
                        msg.channel_id,
                        msg.sender_name,
                        linked=person is not None,
                        channel_agents=None,
                    ),
                    msg.root_id or msg.message_ref,
                )
            return None
        lock = self._channel_locks.setdefault(msg.channel_id, asyncio.Lock())
        async with lock:
            room_ids = self._channel_to_room.get(msg.channel_id)
            if room_ids is None:
                room_ids = await self._create_room_for_channel(
                    channel_id=msg.channel_id,
                    channel_type="direct",
                    acting_sender_id=msg.sender_id,
                    agent_name=buddy.name,
                    sender_name=msg.sender_name,
                    added_by_external_user_id=msg.sender_id,
                    agent_ids=[buddy.agent_id],
                )
        if room_ids is None:
            _warn_no_room(_log_platform(self), msg.channel_id, msg.message_ref)
        return room_ids

    async def _self_mention_to_buddy(
        self, msg: InboundMessage, room_id: str
    ) -> str | None:
        """The agent a message tagging the app reaches.

        The agent the app's handle is an alias of in this room comes first.
        A message that also names an agent here reaches that agent by name,
        so it is left to. Otherwise it reaches the sender's switch-buddy,
        which is added to the room the first time and stays. A sender with no
        linked Switch account or no buddy reaches the room's only agent; with
        none or several, None, having told them how to get a buddy and which
        agents are here."""
        token = msg.self_mention_token
        if token is None:
            return None
        async with self._session_factory() as session:
            aliased = await self._room_store.get_agent_id_by_alias(
                session, room_id, token
            )
            if aliased is not None:
                agent = await self._agent_store.get(session, aliased)
                return agent.name if agent is not None else None
            agents: list[tuple[str, str]] = []
            for agent_id in await self._room_store.get_agent_ids(session, room_id):
                agent = await self._agent_store.get(session, agent_id)
                if agent is not None:
                    agents.append((agent.name, agent.description or ""))
        named = mentionable_text(self._adapter.translate_inbound(msg.content))
        if any(mention_regex(name).search(named) for name, _ in agents):
            return None
        person, buddy = await self._senders_buddy(msg.sender_id)
        if buddy is None and len(agents) == 1:
            return agents[0][0]
        notice: str | None = None
        if buddy is None:
            notice = self._buddy_notice(
                msg.channel_id,
                msg.sender_name,
                linked=person is not None,
                channel_agents=agents,
            )
        elif buddy.name not in {name for name, _ in agents}:
            try:
                await self._room_service.add_agents_to_room(
                    room_id, agent_ids=[buddy.agent_id], added_by_kind="system"
                )
            except RoomAgentsFull as full:
                notice = f"🚫 Your switch-buddy can't join this channel's room: {full}"
                buddy = None
        if notice is not None:
            await self._adapter.admin_message(
                msg.channel_id,
                notice,
                await self._adapter.answer_thread(
                    msg.channel_id, msg.root_id or msg.message_ref
                ),
                message_type=AdminMessageType.SELF_MENTION_UNALIASED.value,
            )
        return buddy.name if buddy is not None else None

    async def _lobby_notice_due(self, sender_id: str) -> bool:
        """Whether someone who wrote in the app's direct chat is due a notice
        there now (the lobby notice, or that the bridge takes no one new), and
        if so, that they are now taken as told.

        At most one per sender in the adapter's `lobby_notice_every_seconds`,
        so a conversation is one notice rather than one per message, and only
        where `_lobby_notice_allowed_today` lets it go. In memory: another
        process, or a restart, tells them again, which is the safe way to be
        wrong."""
        if self._told_recently(sender_id):
            return False
        if not await self._lobby_notice_allowed_today(sender_id):
            return False
        self._note_told(sender_id)
        return True

    async def _limit_notice_due(
        self, sender_id: str, channel_id: str, channel_type: str
    ) -> bool:
        """Whether someone whose message or command was not taken because the
        bridge is at a limit (`BridgeLimitReached`) is told so now: as a lobby
        notice in the app's direct chat (`_lobby_notice_due`), and elsewhere
        at most once per sender and channel in the adapter's
        `lobby_notice_every_seconds`, so a person writing on is not answered
        at every message. Counted apart from lobby notices, so the hello in
        the direct chat does not silence a channel's notice, nor one
        channel's another's."""
        if channel_type == "lobby":
            return await self._lobby_notice_due(sender_id)
        key = (sender_id, channel_id)
        now = time.monotonic()
        told = self._limit_notice_sent.get(key)
        if told is not None and now - told < self._adapter.lobby_notice_every_seconds:
            return False
        self._limit_notice_sent.pop(key, None)
        if len(self._limit_notice_sent) >= _LOBBY_NOTICE_SENDERS_MAX:
            self._limit_notice_sent.pop(next(iter(self._limit_notice_sent)))
        self._limit_notice_sent[key] = now
        return True

    def _told_recently(self, sender_id: str) -> bool:
        told = self._lobby_notice_sent.get(sender_id)
        return (
            told is not None
            and time.monotonic() - told < self._adapter.lobby_notice_every_seconds
        )

    def _note_told(self, sender_id: str) -> None:
        self._lobby_notice_sent.pop(sender_id, None)
        if len(self._lobby_notice_sent) >= _LOBBY_NOTICE_SENDERS_MAX:
            self._lobby_notice_sent.pop(next(iter(self._lobby_notice_sent)))
        self._lobby_notice_sent[sender_id] = time.monotonic()

    async def _lobby_notice_allowed_today(self, sender_id: str) -> bool:
        """Whether a notice in the app's direct chat may go to `sender_id` at
        all, and if so, that it is counted: the bridge is under the adapter's
        daily cap (`lobby_notices_per_day`), and the adapter does not spare
        them (`may_greet`).

        Both are for strangers. A verified linked member
        (`_is_linked_member`) is someone the bridge serves, and is told what
        became of their message whatever the day's count, whoever the adapter
        would spare, and without spending the count.

        The cap is counted over the last 24 hours in this process's memory
        alone (`_lobby_notices_today_in_this_process`): each process that
        holds the bridge in a day, and each restart, counts from nothing, so
        the most that can go out is the cap once per process that held it.
        """
        if await self._is_linked_member(sender_id):
            return True
        cap = self._adapter.lobby_notices_per_day
        sent = self._lobby_notices_today_in_this_process
        now = time.monotonic()
        while sent and now - sent[0] >= _LOBBY_NOTICE_DAY_SECONDS:
            sent.popleft()
        if cap is not None and len(sent) >= cap:
            said = self._lobby_cap_said_at
            if said is None or now - said >= _LOBBY_NOTICE_DAY_SECONDS:
                self._lobby_cap_said_at = now
                logger.warning(
                    "[BRIDGE-IN] %s bridge %s has sent its %d lobby notices for "
                    "the day; people writing to it directly are not answered "
                    "until the oldest is a day old",
                    _log_platform(self),
                    self._bridge_id,
                    cap,
                )
            return False
        if not await self._adapter.may_greet(sender_id):
            logger.info(
                "[BRIDGE-IN] no lobby notice: platform=%s sender=%s "
                "reason=adapter_spares_sender",
                _log_platform(self),
                _log_id(sender_id),
            )
            return False
        if cap is not None:
            sent.append(now)
        return True

    async def _account_refusal_allowed(self, sender_id: str) -> bool:
        """Whether a refused account command from `sender_id` in the app's
        direct chat is answered, on an app with a daily cap
        (`lobby_notices_per_day`): at most
        `_ACCOUNT_REFUSALS_PER_SENDER_PER_DAY` for one sender, each counted
        against the cap. Anyone can type a command to such an app, and every
        answer goes out from its one account."""
        now = time.monotonic()
        answered = self._account_refusals.get(sender_id)
        if answered is None:
            if len(self._account_refusals) >= _LOBBY_NOTICE_SENDERS_MAX:
                self._account_refusals.pop(next(iter(self._account_refusals)))
            answered = self._account_refusals[sender_id] = deque()
        while answered and now - answered[0] >= _LOBBY_NOTICE_DAY_SECONDS:
            answered.popleft()
        if len(answered) >= _ACCOUNT_REFUSALS_PER_SENDER_PER_DAY:
            return False
        if not await self._lobby_notice_allowed_today(sender_id):
            return False
        answered.append(now)
        return True

    async def _lobby_command_allowed(self, cmd: InboundCommand) -> bool:
        """Whether a command typed in the app's direct chat is run: its
        sender has typed fewer than `LOBBY_COMMANDS_PER_MINUTE` there in the
        last minute, counting the ones not run, so someone typing on has to
        stop for a minute. The first one not run since one was is logged as a
        warning and answered with why, where a notice in that chat may go to
        them at all (`_lobby_notice_allowed_today`, which spends the day's
        count for it); the rest are neither answered nor logged above debug.
        In memory, like `_lobby_notice_due`."""
        now = time.monotonic()
        sent = self._lobby_commands.pop(cmd.sender_id, None)
        if sent is None:
            sent = _LobbyCommands(arrived=deque(), told=False)
            if len(self._lobby_commands) >= _LOBBY_NOTICE_SENDERS_MAX:
                self._lobby_commands.pop(next(iter(self._lobby_commands)))
        while sent.arrived and now - sent.arrived[0] >= _LOBBY_COMMAND_WINDOW_SECONDS:
            sent.arrived.popleft()
        sent.arrived.append(now)
        self._lobby_commands[cmd.sender_id] = sent
        if len(sent.arrived) <= LOBBY_COMMANDS_PER_MINUTE:
            sent.told = False
            return True
        first = not sent.told
        sent.told = True
        logger.log(
            logging.WARNING if first else logging.DEBUG,
            "[BRIDGE-IN] %s command %s from %s in direct chat %s dropped: more "
            "than %d a minute",
            _log_platform(self),
            cmd.command,
            _log_id(cmd.sender_id),
            _log_id(cmd.channel_id),
            LOBBY_COMMANDS_PER_MINUTE,
        )
        if first and await self._lobby_notice_allowed_today(cmd.sender_id):
            await self._adapter.answer_command(
                cmd,
                f"🚫 Your `{cmd.command}` command was not run. Slow down: "
                f"commands here are limited to {LOBBY_COMMANDS_PER_MINUTE} a "
                "minute. Wait a minute before the next one; any sent sooner "
                "are not run or answered either.",
            )
        return False

    async def _stops_an_agent_in_own_buddy_room(self, cmd: InboundCommand) -> bool:
        """Whether `cmd`, typed in the app's direct chat, stops an agent
        (`STOP_COMMANDS`) in the sender's own buddy room (`_owns_room`). No
        limit on that chat holds one back, as no allowance does in a room
        (`SendLimits.admit_command`), so stopping an agent always works
        there. Only once the room is known to be theirs: anyone else typing
        one on is paced like any other command, and so are their notices."""
        if cmd.command not in STOP_COMMANDS:
            return False
        rooms = self._channel_to_room.get(cmd.channel_id)
        return rooms is not None and await self._owns_room(cmd.sender_id, rooms[0])

    async def _handle_post(self, msg: InboundMessage) -> str | None:
        """`_handle_inbound_message`, once for each post, however often it is
        handed on: read back after the bridge moved, or sent again by the
        platform.

        A copy of a post handled all the way through returns the event it
        became and does nothing else, so a card answer, a guidance reply, a
        Switch Trust check and its notice, or an upload does not run twice. A
        copy of a post whose handling failed or is still under way is handled
        again, as before, and its rows are written once (`_post_source`).

        A channel's posts are handled one at a time, in the order they
        arrived: a post's files are downloaded as it is handled, and a post
        sent after it must not reach the room first.
        """
        order = self._channel_order.setdefault(msg.channel_id, asyncio.Lock())
        async with order:
            return await self._handle_post_in_order(msg)

    async def _handle_post_in_order(self, msg: InboundMessage) -> str | None:
        receipt_id = await self._take_post(msg)
        if receipt_id is None:
            logger.info(
                "[BRIDGE-IN] post %s in channel %s was handled already; not "
                "handling it again",
                msg.message_ref,
                msg.channel_id,
            )
            return await self._event_for_external_post(msg.message_ref)
        relayed = await self._handle_inbound_message(msg)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            await self._receipts.mark_handled(session, receipt_id=receipt_id)
            await self._receipts.prune(session)
            await session.commit()
        return relayed

    async def _take_post(self, msg: InboundMessage) -> str | None:
        """The receipt this copy of a post is handled under, or None when a
        copy before it was handled all the way through. Claimed and committed
        before any of the handling, so a copy that comes after it is refused."""
        source = _post_source(self._bridge_id, msg.channel_id, msg.message_ref)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            receipt = await self._receipts.claim(
                session, platform=self._bridge_type, external_event_id=source
            )
            if receipt is not None:
                await session.commit()
                return receipt.id
            taken = await self._receipts.find(
                session, platform=self._bridge_type, external_event_id=source
            )
        if taken is None or taken.handled_at is not None:
            return None
        return taken.id

    async def _handle_inbound_message(self, msg: InboundMessage) -> str | None:
        """Write a platform message into its room as its sender, and return
        the event it became, or None when it was not relayed.

        A room that is frozen or archived takes no posts
        (`room_read_only.py`): the router refuses the row, and the sender is
        told their message did not reach the room (`_tell_read_only`), as
        they are told of a Switch Trust block. A message too long or sent
        faster than the sender's allowance is refused before Switch Trust
        reads it or a file of it is stored (`send_limits.py`), and the sender
        is told (`_tell_message_refused`).
        """
        logger.debug(
            "[BRIDGE-IN] channel=%s sender=%s content=%s",
            msg.channel_id,
            msg.sender_name,
            msg.content[:80],
        )
        if await self._is_registered_agent(msg.sender_name):
            # A bridged Switch agent's own message echoed back from the platform.
            # The agent posts natively in the Switch room (that is where agents
            # see each other), so re-importing the echo would double-post it and spawn a
            # duplicate "user" identity for the agent. Drop it. Note
            # this is by *name*, so genuine third-party bots and humans still
            # bridge in normally.
            logger.debug(
                "[BRIDGE-IN] dropping echo from Switch agent %s", msg.sender_name
            )
            return None
        # Before anything the message causes, a room made for its channel
        # included, so all of it is reported as its sender's.
        # Called on the class, as a test's stand-in bridge has no such method.
        await CollaborationCore._attribute_sender(
            self, msg.sender_id, from_app=msg.sender_is_app
        )
        if msg.channel_type == "lobby":
            # The app's direct messages ("lobby"): a room with the sender's
            # switch-buddy once they have one.
            reached = await self._remember_lobby_sender(msg.sender_id, msg.sender_name)
            if reached is not None:
                if await self._lobby_notice_due(msg.sender_id):
                    await self._adapter.admin_message(
                        msg.channel_id, f"🚫 {reached}", msg.root_id or msg.message_ref
                    )
                return None
            # The direct chat is a room with the sender's switch-buddy, and
            # the message goes on into it below.
            try:
                if await self._buddy_dm_room(msg) is None:
                    return None
            except BridgeLimitReached as reached_limit:
                await self._tell_limit_reached(msg, reached_limit)
                return None
        if box_cluster_on() and await self._already_handed_in(msg):
            # A second copy of a post already in its room (a bridge that hears
            # each post on several connections, or fetches missed posts after
            # a reconnect) is not a second message. Only with a box cluster:
            # without one the inbound path is as before, with no extra read.
            return None
        # An answer typed in words, or a word that a card is waiting. It does
        # not consume the message: the room still sees what was said.
        answered_card = await self._handle_text_answer(msg)
        room_ids = self._channel_to_room.get(msg.channel_id)
        if room_ids is None:
            lock = self._channel_locks.setdefault(msg.channel_id, asyncio.Lock())
            async with lock:
                room_ids = self._channel_to_room.get(msg.channel_id)
                if room_ids is None:
                    try:
                        room_ids = await self._create_room_for_channel(
                            channel_id=msg.channel_id,
                            channel_type=msg.channel_type,
                            acting_sender_id=msg.sender_id,
                            agent_name=msg.agent_name,
                            sender_name=msg.sender_name,
                            channel_name=msg.channel_name,
                        )
                    except BridgeLimitReached as reached:
                        await self._tell_limit_reached(msg, reached)
                        return None
            if room_ids is None:
                _warn_no_room(_log_platform(self), msg.channel_id, msg.message_ref)
                return None

        room_id, transport_room_id = room_ids

        # A bot @mention carries no agent name in its text (the platform tags the
        # bot, not the agent). Resolve which agent it addresses so we can inject
        # an `@<agent>` the addressing layer matches on.
        mention_target: str | None = None
        if msg.self_mention_token is not None:
            mention_target = await self._self_mention_to_buddy(msg, room_id)

        await self._repair_placeholder_username(msg.sender_id, msg.sender_name)
        try:
            human_actor = await self._ensure_human_in_room(
                external_user_id=msg.sender_id,
                external_username=msg.sender_name,
                room_id=room_id,
                transport_room_id=transport_room_id,
            )
        except BridgeLimitReached as reached:
            await self._tell_limit_reached(msg, reached)
            return None
        if human_actor is None:
            logger.warning(
                "[BRIDGE-IN] hand-in dropped: platform=%s channel=%s post=%s "
                "room=%s reason=no_sender_identity",
                _log_platform(self),
                _log_id(msg.channel_id),
                _log_id(msg.message_ref),
                room_id,
            )
            return None

        content = self._adapter.translate_inbound(msg.content)
        # What the person wrote, which is what the length limit is held to:
        # the `@name`, notes and Switch Trust annotation added below are
        # Switch's, and the room makes space for them (`send_limits.py`).
        authored = content
        # Before Switch Trust reads it or a file of it is stored, so a
        # message refused for its length or pace costs neither.
        try:
            human_actor.admit_message(authored, transport_room_id)
        except MessageRefused as refused:
            await self._tell_message_refused(msg, refused, transport_room_id)
            return None
        cast(HumanActor, human_actor).edit_refusal_told = False
        if msg.pending_files:
            msg = await self._with_downloads(msg)

        # Bridge threads inbound: if the external post replied into a thread,
        # resolve that external root to the room event we bridged for it.
        thread_root_id: str | None = None
        if msg.root_id is not None:
            thread_root_id = await self._event_for_external_post(msg.root_id)
            if thread_root_id is None:
                logger.info(
                    "[BRIDGE-IN] no room message mapped for external root %s; "
                    "posting top-level in room %s",
                    msg.root_id,
                    transport_room_id,
                )

        # A reply to the app's own message answers whoever posted it. An answer
        # to a card is the card's, not a message to its agent.
        if mention_target is None and msg.replies_to_app and not answered_card:
            mention_target = await self._reply_target(room_id, thread_root_id, content)

        if mention_target is not None and (
            mention_regex(mention_target).search(mentionable_text(content)) is None
        ):
            content = f"@{mention_target} {content}"
        logger.debug(
            "[BRIDGE-IN] writing to room=%s as human=%s attachments=%d",
            transport_room_id,
            human_actor.transport_user_id,
            len(msg.attachments),
        )

        if msg.attachments:
            msg = await self._within_media_limits(msg, human_actor)

        # An attachment the platform offered but we could not relay must be
        # visible in the room, not swallowed. Append it to the message body so
        # both the agent and the humans see that a file went missing.
        if msg.attachment_failures:
            notes = "\n".join(
                f"_{failure.filename} did not come through: {failure.reason}_"
                for failure in msg.attachment_failures
            )
            content = f"{content}\n{notes}" if content.strip() else notes

        # The room's own workspace, whose organization's policy applies: a
        # channel's first message runs in the bridge's until its room exists.
        tenant_id = await self._room_tenant(room_id)
        if not msg.attachments:
            check = await check_message(
                self._trust_client,
                self._session_factory,
                tenant_id=tenant_id,
                role="user",
                content=content,
                room_id=room_id,
                agent=None,
            )
            # A REDACTED verdict with nothing to redact with is not safe to
            # treat as a pass: sending the original content then would be
            # indistinguishable from not checking at all, so it is handled
            # like a block.
            if check.blocked or (
                check.outcome == "redacted" and check.redacted_content is None
            ):
                logger.warning(
                    "[BRIDGE-IN] message from %s not relayed — Switch Trust "
                    "outcome=%s (policy=%s) — room %s",
                    msg.sender_name,
                    check.outcome,
                    check.policy_id,
                    transport_room_id,
                )
                await self._post_sender_notice(
                    msg,
                    "🚫 Your message was blocked by Switch Trust and was not "
                    "delivered to the room. You can still see it, but agents "
                    "can't access it.",
                    AdminMessageType.TRUST_BLOCKED,
                )
                return None
            if check.redacted_content is not None:
                content = check.redacted_content
            annotation = trust_annotation(check)
            if annotation is not None:
                content = f"{content}\n\n{annotation}"
            _mark_sending()
            try:
                with writes_derived_from(
                    human_actor.client_id,
                    _post_source(self._bridge_id, msg.channel_id, msg.message_ref),
                ):
                    event_id = await human_actor.send_message(
                        transport_room_id,
                        content,
                        format="markdown",
                        thread_root_id=thread_root_id,
                        metered=True,
                        extra_content=_inbound_extra_content(
                            msg, check, answered_card=answered_card
                        ),
                        authored=authored,
                    )
            except MessageRefused as refused:
                await self._tell_message_refused(msg, refused, transport_room_id)
                return None
            except RoomReadOnly as refused:
                await self._tell_read_only(msg, refused)
                return None
            if event_id is None:
                logger.error(
                    "[BRIDGE-IN] failed to relay message from %s into room %s — "
                    "it will not reach the room",
                    msg.sender_name,
                    transport_room_id,
                )
                return None
            # Tell the sender what happened only now that the message is
            # actually confirmed to have reached the room — posting this
            # beforehand risks telling them their message was flagged/
            # redacted when it never got there at all.
            if check.redacted_content is not None:
                redaction_notice = trust_redaction_notice(check)
                if redaction_notice is not None:
                    await self._post_sender_notice(
                        msg, redaction_notice, AdminMessageType.TRUST_REDACTED
                    )
            if annotation is not None:
                # The room itself never relays a human-authored event back out
                # to a platform (see handle_outbound_message's human-sender
                # skip), so without this the sender would never see the
                # annotation their own client just appended to their message.
                notice_type = (
                    AdminMessageType.TRUST_ALERTED
                    if check.outcome == "alerted"
                    else AdminMessageType.TRUST_ERRORED
                )
                await self._post_sender_notice(msg, annotation, notice_type)
            if msg.attachment_failures:
                await self._tell_attachments_not_relayed(msg)
            # Record the correlation so a later reply (either direction) threads.
            await self._record_message_map(
                external_channel_id=msg.channel_id,
                transport_event_id=event_id,
                external_post_id=msg.message_ref,
            )
            return event_id

        # A message with files is checked as a whole before anything is
        # uploaded: the typed text exactly as above, and each file through the
        # text it carries (`trust/attachments.py`), so a refusal of either
        # leaves nothing of the message in the room.
        caption_check: TrustCheckResult | None = None
        files_check = AttachmentsVerdict()
        if await trust_is_active(self._trust_client, tenant_id):
            files = [(a.data, a.filename, a.mimetype) for a in msg.attachments]
            files_check_task = check_attachments(
                self._trust_client,
                self._session_factory,
                tenant_id=tenant_id,
                role="user",
                files=files,
                room_id=room_id,
                agent=None,
            )
            if content.strip():
                caption_check, files_check = await asyncio.gather(
                    check_message(
                        self._trust_client,
                        self._session_factory,
                        tenant_id=tenant_id,
                        role="user",
                        content=content,
                        room_id=room_id,
                        agent=None,
                    ),
                    files_check_task,
                )
            else:
                files_check = await files_check_task
        caption_refused = caption_check is not None and (
            caption_check.blocked
            or (
                caption_check.outcome == "redacted"
                and caption_check.redacted_content is None
            )
        )
        if caption_refused or files_check.blocked:
            logger.warning(
                "[BRIDGE-IN] message with %d attachment(s) from %s not relayed: "
                "Switch Trust text outcome=%s, files: %s, room %s",
                len(msg.attachments),
                msg.sender_name,
                caption_check.outcome if caption_check is not None else "unchecked",
                "; ".join(files_check.block_reasons) or "not blocked",
                transport_room_id,
            )
            if files_check.blocked:
                notice = (
                    "🚫 Your message was blocked by Switch Trust and was not "
                    f"delivered to the room: {'; '.join(files_check.block_reasons)}. "
                    "You can still see it, but agents can't access it."
                )
            else:
                notice = (
                    "🚫 Your message was blocked by Switch Trust and was not "
                    "delivered to the room. You can still see it, but agents "
                    "can't access it."
                )
            await self._post_sender_notice(msg, notice, AdminMessageType.TRUST_BLOCKED)
            return None
        if caption_check is not None and caption_check.redacted_content is not None:
            content = caption_check.redacted_content
        caption_annotation = (
            trust_annotation(caption_check) if caption_check is not None else None
        )
        trust_notes = [
            *([caption_annotation] if caption_annotation is not None else []),
            *files_check.notes,
        ]
        if trust_notes:
            notes_text = "\n".join(trust_notes)
            content = f"{content}\n\n{notes_text}" if content.strip() else notes_text

        # Caption convention: the text rides as the caption on the first
        # attachment so "text + one image" reaches the agent as a single event;
        # remaining attachments are sent as bare media events. The first media
        # event stands in for the post for threading / correlation purposes.
        caption = content if content.strip() else None
        first_event_id: str | None = None
        total = len(msg.attachments)
        # A platform post hands us all its files at once, so the group is known
        # up front — no waiting on the receiving side to learn how many to
        # expect. The room carries them as `total` events sharing this id.
        # Derived from the post, as the files' rows are: a second delivery of
        # a post whose first stopped partway writes the files still missing
        # into the same group, which then completes.
        source = _post_source(self._bridge_id, msg.channel_id, msg.message_ref)
        group_id = str(uuid.uuid5(uuid.NAMESPACE_URL, source)) if total > 1 else None
        _mark_sending()
        try:
            for index, attachment in enumerate(msg.attachments):
                media_uri = await human_actor.upload_media(
                    attachment.data, attachment.mimetype, attachment.filename
                )
                msgtype = (
                    "m.image" if attachment.mimetype.startswith("image/") else "m.file"
                )
                # Numbered from the post and the file's place in it, as the
                # text above is, so a second delivery of the post writes no
                # file twice.
                with writes_derived_from(human_actor.client_id, f"{source}\x1f{index}"):
                    event_id = await human_actor.send_media(
                        transport_room_id,
                        media_uri,
                        attachment.filename,
                        attachment.mimetype,
                        len(attachment.data),
                        msgtype=msgtype,
                        caption=caption if index == 0 else None,
                        thread_root_id=thread_root_id,
                        group=(
                            {"id": group_id, "index": index, "total": total}
                            if group_id is not None
                            else None
                        ),
                        metered=True,
                        extra_content=_inbound_extra_content(
                            msg, caption_check, answered_card=answered_card
                        ),
                        authored=authored if index == 0 else None,
                    )
                if event_id is None:
                    logger.error(
                        "[BRIDGE-IN] failed to relay attachment %s from %s into "
                        "room %s",
                        attachment.filename,
                        msg.sender_name,
                        transport_room_id,
                    )
                if index == 0:
                    first_event_id = event_id
        except MessageRefused as refused:
            # Admitted above, so only a row longer than any may be: the
            # caption with what Switch wrote into it (`require_row_length`).
            await self._tell_message_refused(msg, refused, transport_room_id)
            return None
        except RoomReadOnly as refused:
            await self._tell_read_only(msg, refused)
            return None

        if first_event_id is not None:
            # As for a text-only message, the sender hears what Switch Trust
            # did only once the message is confirmed in the room.
            if caption_check is not None and caption_check.redacted_content is not None:
                redaction_notice = trust_redaction_notice(caption_check)
                if redaction_notice is not None:
                    await self._post_sender_notice(
                        msg, redaction_notice, AdminMessageType.TRUST_REDACTED
                    )
            if trust_notes:
                flagged = files_check.flagged or (
                    caption_check is not None and caption_check.outcome == "alerted"
                )
                await self._post_sender_notice(
                    msg,
                    "\n".join(trust_notes),
                    AdminMessageType.TRUST_ALERTED
                    if flagged
                    else AdminMessageType.TRUST_ERRORED,
                )
            if msg.attachment_failures:
                await self._tell_attachments_not_relayed(msg)
            await self._record_message_map(
                external_channel_id=msg.channel_id,
                transport_event_id=first_event_id,
                external_post_id=msg.message_ref,
            )
        return first_event_id

    async def _tell_limit_reached(
        self, msg: InboundMessage, reached: BridgeLimitReached
    ) -> None:
        """Tell the sender their message was not relayed because the bridge is
        at a limit its operator set, at most as often as `_limit_notice_due`
        lets."""
        logger.warning(
            "[BRIDGE-IN] message from %s in channel %s not relayed: %s",
            msg.sender_name,
            msg.channel_id,
            reached,
        )
        if not await self._limit_notice_due(
            msg.sender_id, msg.channel_id, msg.channel_type
        ):
            return
        await self._post_sender_notice(
            msg,
            f"🚫 Your message was not delivered. {reached}",
            AdminMessageType.MESSAGE_REFUSED,
        )

    def set_inbound_limits(self, limits: InboundLimits) -> None:
        """What this bridge takes in from its platform (`inbound_limits.py`).
        Set by the lifecycle before the bridge starts."""
        self._inbound_limits = limits
        self._downloads = asyncio.Semaphore(limits.downloads_at_once)

    async def _with_downloads(self, msg: InboundMessage) -> InboundMessage:
        """`msg` with the files it named downloaded, once it is admitted.

        A message's files past `files_per_message` are not downloaded, and
        each file is held to the size limit: one the platform reports over it
        is not fetched, and one that runs past it is stopped as it is read.
        The bridge runs at most `downloads_at_once` downloads, whoever sent
        them. Every file not relayed is told in the room, with why."""
        limits = self._inbound_limits
        if self._downloads is None:
            self._downloads = asyncio.Semaphore(limits.downloads_at_once)
        taken = msg.pending_files[: limits.files_per_message]
        failures = list(msg.attachment_failures)
        for file in msg.pending_files[limits.files_per_message :]:
            failures.append(
                AttachmentFailure(
                    filename=file.filename,
                    reason=f"a message brings at most {limits.files_per_message} "
                    "files into Switch; send the rest in another message",
                )
            )
        attachments = list(msg.attachments)
        for file in taken:
            downloaded = await self._download(file)
            if isinstance(downloaded, AttachmentFailure):
                failures.append(downloaded)
            else:
                attachments.append(downloaded)
        return msg.model_copy(
            update={
                "attachments": attachments,
                "attachment_failures": failures,
                "pending_files": [],
            }
        )

    async def _download(self, file: PendingFile) -> Attachment | AttachmentFailure:
        limit = self._max_attachment_bytes
        if file.size is not None and file.size > limit:
            logger.info(
                "[BRIDGE-IN] %s attachment %s is %d bytes, over the %d cap",
                _log_platform(self),
                file.filename,
                file.size,
                limit,
            )
            return AttachmentFailure.too_large(file.filename, limit)
        assert self._downloads is not None
        try:
            async with self._downloads:
                return await self._adapter.download_inbound_file(file)
        except FileTooLarge:
            return AttachmentFailure.too_large(file.filename, limit)
        except Exception:
            # The reason is read by the person who sent the file, so it names
            # no raw error: that is in the log.
            logger.exception(
                "[BRIDGE-IN] failed to download %s attachment %s",
                _log_platform(self),
                file.filename,
            )
            return AttachmentFailure.not_downloaded(file.filename, _platform_name(self))

    async def _tell_attachments_not_relayed(self, msg: InboundMessage) -> None:
        """Tell whoever posted a message that some of its files never reached
        the room.

        The room's copy says so too, but a platform is never sent back its own
        people's messages, so without this the sender would think the agents
        had the file. Told once the message is in the room, like Switch
        Trust's notices, so a message that never got there is not told this.
        """
        failures = msg.attachment_failures
        escape = self._adapter.escape_label_for_body
        if len(failures) == 1:
            body = (
                f"Your file **{escape(failures[0].filename)}** didn't come "
                f"through, so no agent can see it: {failures[0].reason}."
            )
        else:
            lines = "\n".join(
                f"• **{escape(failure.filename)}**: {failure.reason}"
                for failure in failures
            )
            body = (
                "Some of your files didn't come through, so no agent can see "
                f"them:\n{lines}"
            )
        await self._post_sender_notice(
            msg, body, AdminMessageType.ATTACHMENT_NOT_RELAYED
        )

    async def _tell_message_refused(
        self, msg: InboundMessage, refused: MessageRefused, transport_room_id: str
    ) -> None:
        """Tell the sender why Switch did not write their message into the
        room: too long, or sent too fast. A sender over their allowance is told
        once for a run of refusals, until their allowance has refilled, not
        once for every message refused in it; each refusal is counted either
        way (`SendRateLimited.first`)."""
        if isinstance(refused, SendRateLimited) and not refused.first:
            return
        logger.warning(
            "[BRIDGE-IN] message from %s not relayed into room %s: %s",
            msg.sender_name,
            transport_room_id,
            refused.reason,
        )
        await self._post_sender_notice(
            msg,
            f"🚫 Your message was not delivered to the room. {refused}",
            AdminMessageType.MESSAGE_REFUSED,
        )

    async def _tell_command_limit_reached(
        self, cmd: InboundCommand, reached: BridgeLimitReached
    ) -> None:
        """Tell the sender their command was not run because the bridge is at
        a limit its operator set, as a message is told (`_tell_limit_reached`),
        and as seldom."""
        logger.warning(
            "[BRIDGE-IN] command %s from %s in channel %s not run: %s",
            cmd.command,
            cmd.sender_name,
            cmd.channel_id,
            reached,
        )
        if not await self._limit_notice_due(
            cmd.sender_id, cmd.channel_id, cmd.channel_type
        ):
            return
        await self._answer_channel_command(
            cmd, f"🚫 Your `{cmd.command}` command was not run. {reached}"
        )

    async def _tell_command_served_elsewhere(self, cmd: InboundCommand) -> None:
        """Answer a slash command this app got in a channel whose room runs
        through another app of the same channel (`_create_room_for_channel`),
        which is otherwise left with no answer: the `!` form reaches every app
        in the channel, the one with the room among them.

        Only a command that reached this app alone (`only_this_app`): a typed
        one reached the other app too, which runs it. The answer goes under
        the post the command made, where it said its result would be, when
        there is one."""
        if not cmd.only_this_app:
            return
        with tenant_scope(self._bridge_tenant_id):
            elsewhere = await self._room_service.room_for_channel_elsewhere(
                self._bridge_id, cmd.channel_id
            )
        if elsewhere is None:
            return
        typed = f"!{cmd.command} {cmd.args}".rstrip()
        text = (
            "This channel's Switch room runs through another Switch app here, "
            f"so this one can't run `{cmd.command}`. Type `{typed}` instead, "
            "which reaches that app too."
        )
        if cmd.message_ref is not None:
            await self._say_in_channel(cmd.channel_id, text, cmd.message_ref)
        else:
            await self._adapter.answer_command(cmd, text)

    async def _tell_command_refused(
        self, cmd: InboundCommand, refused: MessageRefused, transport_room_id: str
    ) -> None:
        """Tell the sender why Switch did not run their command: it came
        faster than their allowance (`SendLimits.admit_command`), or its
        arguments were too long. Told once for a run of refusals, as for a
        message (`_tell_message_refused`)."""
        if isinstance(refused, SendRateLimited) and not refused.first:
            return
        logger.warning(
            "[BRIDGE-IN] command %s from %s not run in room %s: %s",
            cmd.command,
            cmd.sender_name,
            transport_room_id,
            refused.reason,
        )
        await self._answer_channel_command(
            cmd, f"🚫 Your `{cmd.command}` command was not run. {refused}"
        )

    async def _tell_read_only(self, msg: InboundMessage, refused: RoomReadOnly) -> None:
        logger.warning(
            "[BRIDGE-IN] message from %s in channel %s not relayed: the room is %s",
            msg.sender_name,
            msg.channel_id,
            refused.state,
        )
        await self._post_sender_notice(
            msg, _read_only_notice(refused), AdminMessageType.ROOM_READ_ONLY
        )

    async def _within_media_limits(
        self, msg: InboundMessage, human_actor: Actor[ClientConfig]
    ) -> InboundMessage:
        """`msg`, or `msg` with none of its files when they are past the limits
        on one post, one sender's bytes or the workspace's stored total
        (`media_limits.py`). The files go as one, so a post is never stored in
        part, and each is told in the room with why; the words still go."""
        try:
            await human_actor.admit_media([len(a.data) for a in msg.attachments])
        except MessageRefused as refused:
            logger.warning(
                "[BRIDGE-IN] %d file(s) from %s not relayed into channel %s: %s",
                len(msg.attachments),
                msg.sender_name,
                msg.channel_id,
                refused.reason,
            )
            return msg.model_copy(
                update={
                    "attachments": [],
                    "attachment_failures": [
                        *msg.attachment_failures,
                        *(
                            AttachmentFailure(filename=a.filename, reason=str(refused))
                            for a in msg.attachments
                        ),
                    ],
                }
            )
        return msg

    async def _post_sender_notice(
        self, msg: InboundMessage, body: str, message_type: AdminMessageType
    ) -> None:
        """Tell the sender, and only the sender, what happened to their
        message: what Switch Trust did with it (blocked, redacted, flagged, or
        not fully checked), that its room takes no posts, or that Switch
        refused it (`_tell_message_refused`).

        Each of these is about what one person wrote, so it goes to them the
        way the platform allows (`private_notice_delivery`). Where it has no
        private route, or the private one fails, the notice is posted in the
        channel and a warning says everyone there saw it: a sender left not
        knowing their message was blocked is worse than a notice others can
        read. In a direct conversation the channel is already private. An
        app's post, or one from an account many people share (Telegram's
        stand-in for anonymous admins), has no one person to reach, so its
        notice goes straight to the channel. So does one to a stranger on an
        app whose messages to new contacts are kept to a daily cap
        (`_private_notice_is_to_a_new_contact`). Never lets a failed notice
        take the inbound message down with it, which mirrors
        `AgentCore._post_trust_blocked_notice`."""
        delivery = self._adapter.private_notice_delivery
        no_one_to_reach = (
            msg.sender_is_app
            or self._adapter.unlinkable_account_reason(msg.sender_id) is not None
        )
        if msg.channel_type != "direct":
            if no_one_to_reach:
                logger.info(
                    "The %s notice for %s goes in channel %s: an "
                    "app or a shared account has no one person to tell",
                    message_type.value,
                    msg.sender_name,
                    msg.channel_id,
                )
            elif delivery == "in_channel":
                logger.warning(
                    "%s has no way to reach one person privately: posting the "
                    "%s notice for %s in channel %s, where "
                    "everyone in it sees it",
                    self._adapter.platform_name,
                    message_type.value,
                    msg.sender_name,
                    msg.channel_id,
                )
            elif msg.channel_type == "lobby" or not (
                await self._sender_notice_is_to_a_new_contact(msg, message_type)
            ):
                try:
                    await self._adapter.notify_privately(
                        channel_id=msg.channel_id,
                        channel_name=msg.channel_name,
                        user_id=msg.sender_id,
                        content=body,
                        # Where the sender is looking: their thread, or the
                        # channel itself for a top-level message, since a
                        # private notice opens no thread anyone would see.
                        thread_root_id=msg.root_id,
                    )
                    return
                except PrivateNoticeRefused as refused:
                    logger.warning(
                        "%s would not let the bot reach %s privately (%s): "
                        "posting the %s notice in channel %s "
                        "instead, where everyone in it sees it",
                        self._adapter.platform_name,
                        msg.sender_name,
                        refused,
                        message_type.value,
                        msg.channel_id,
                    )
                except Exception:
                    logger.warning(
                        "Could not send the %s notice to %s by %s: "
                        "posting it in channel %s instead, where everyone in it "
                        "sees it",
                        message_type.value,
                        msg.sender_name,
                        delivery,
                        msg.channel_id,
                        exc_info=True,
                    )
        try:
            await self._adapter.admin_message(
                msg.channel_id,
                body,
                await self._adapter.answer_thread(
                    msg.channel_id, msg.root_id or msg.message_ref
                ),
                message_type=message_type.value,
            )
        except Exception:
            logger.warning(
                "Could not post a sender notice to channel %s",
                msg.channel_id,
                exc_info=True,
            )

    async def _sender_notice_is_to_a_new_contact(
        self, msg: InboundMessage, message_type: AdminMessageType
    ) -> bool:
        """`_private_notice_is_to_a_new_contact` for `_post_sender_notice`,
        saying why its notice goes in the channel when it does; taken as so
        when it can't be told (the database briefly out): the notice then
        goes in the channel, with a warning, rather than taking the message
        down with it."""
        try:
            new_contact = await self._private_notice_is_to_a_new_contact(msg.sender_id)
        except Exception:
            logger.warning(
                "Could not tell whether %s is a linked member: posting the %s "
                "notice in channel %s, where everyone in it sees it",
                msg.sender_name,
                message_type.value,
                msg.channel_id,
                exc_info=True,
            )
            return True
        if new_contact:
            logger.info(
                "The %s notice for %s goes in channel %s: they aren't a "
                "linked member, and %s keeps messages to new contacts to "
                "its daily cap",
                message_type.value,
                msg.sender_name,
                msg.channel_id,
                self._adapter.platform_name,
            )
        return new_contact

    async def _private_notice_is_to_a_new_contact(self, sender_id: str) -> bool:
        """Whether a notice to `sender_id` by direct message would be one
        more message to someone the app does not serve, on an app that keeps
        those to a daily cap (`lobby_notices_per_day`): they are not a
        verified linked member. Such a notice about what they wrote in a
        channel goes in that channel instead, so it neither spends the day's
        hellos nor reaches anyone the adapter spares (`may_greet`)."""
        return (
            self._adapter.private_notice_delivery == "direct_message"
            and self._adapter.lobby_notices_per_day is not None
            and not await self._is_linked_member(sender_id)
        )

    async def _answer_channel_command(self, cmd: InboundCommand, text: str) -> None:
        """Answer a command typed in a channel as `_post_sender_notice`
        answers a message there: in the channel when a direct message would
        go to a new contact (`_private_notice_is_to_a_new_contact`), and
        otherwise the adapter's way (`answer_command`)."""
        if cmd.channel_type not in (
            "direct",
            "lobby",
        ) and await self._private_notice_is_to_a_new_contact(cmd.sender_id):
            await self._say_in_channel(
                cmd.channel_id, text, cmd.root_id or cmd.message_ref
            )
            return
        await self._adapter.answer_command(cmd, text)

    async def _handle_account_command(self, cmd: InboundCommand) -> None:
        """A chat account confirming, listing or dropping its own links,
        answered here rather than in a room (CHOO-4121).

        None of it is about a room, so no room is made or needed for the
        conversation it was typed in. The account is the one the platform says
        sent the command, and only it is touched.

        A slash command, a button or a direct conversation reaches this server
        alone. A command typed in a channel may reach the apps of other Switch
        servers in the same workspace as well, so there only a server with
        something to say about the account answers.

        A command post runs once, however often it is handed on: read back
        after the bridge moved, or sent again by the platform. Unlike a room
        command, nothing it writes is written from the post, and a second run
        is not harmless: its code is used up by then, and a link made since
        would be undone. The post is claimed in the transaction that runs it,
        so a run that fails leaves it to run again.
        """
        only_here = cmd.reply_ref is not None or cmd.channel_type in (
            "direct",
            "lobby",
        )
        reply: str | None
        # The link the command confirmed is in this app: the way back says so.
        linked_here = False
        # The answer turns down an account that is linked to nobody here, or
        # a code that confirmed nothing: anyone can make one, so on an app
        # with a daily cap they are paced (`_account_refusal_allowed`),
        # whatever the answer says.
        refused = True
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            receipt_id: str | None = None
            if cmd.message_ref is not None:
                receipt = await self._receipts.claim(
                    session,
                    platform=self._bridge_type,
                    external_event_id=_post_source(
                        self._bridge_id, cmd.channel_id, cmd.message_ref
                    ),
                )
                if receipt is None:
                    logger.info(
                        "Did not run %s from %s in channel %s again: that post "
                        "has run it already",
                        cmd.command,
                        cmd.sender_name,
                        cmd.channel_id,
                    )
                    return
                receipt_id = receipt.id
            account = await self._external_user_store.get_by_external_id(
                session, self._bridge_id, cmd.sender_id
            )
            if cmd.command == "link-account":
                code = cmd.args.strip()
                if not code:
                    reply = LINK_USAGE
                elif account is None:
                    # A link is only ever waiting for an account Switch has a
                    # record of, so a code from one it has none of matches
                    # nothing.
                    reply = CODE_REFUSED if only_here else None
                else:
                    reply = await confirm_with_code(
                        session,
                        external_user_store=self._external_user_store,
                        user_store=self._user_store,
                        account=account,
                        account_name=self._adapter.known_user_label(
                            account.external_user_id, account.external_username
                        ).display_name,
                        code=code,
                        only_here=only_here,
                        telemetry=getattr(self, "_telemetry", None),
                    )
                    linked_here = reply not in (None, CODE_REFUSED)
                    refused = not linked_here
            elif account is None:
                reply = NOT_LINKED if only_here else None
            else:
                claims = await self._external_user_store.claims_for(
                    session, [account.id]
                )
                refused = not claims.get(account.id)
                reply = await unlink_account(
                    session,
                    external_user_store=self._external_user_store,
                    user_store=self._user_store,
                    room_service=self._room_service,
                    account=account,
                    wanted=cmd.args,
                    only_here=only_here,
                )
            if receipt_id is not None:
                await self._receipts.mark_handled(session, receipt_id=receipt_id)
                await self._receipts.prune(session)
                await session.commit()
        if reply is None:
            logger.info(
                "Left %s from %s in channel %s unanswered: nothing on this server "
                "is about that account, and another Switch server in the "
                "workspace may have it",
                cmd.command,
                cmd.sender_name,
                cmd.channel_id,
            )
            return
        if (
            cmd.channel_type == "lobby"
            and self._adapter.lobby_notices_per_day is not None
            and refused
            and not await self._account_refusal_allowed(cmd.sender_id)
        ):
            logger.info(
                "[BRIDGE-IN] left %s unanswered: platform=%s sender=%s "
                "reason=account_refusals_paced",
                cmd.command,
                _log_platform(self),
                _log_id(cmd.sender_id),
            )
            return
        # After the session has closed: a rejected code may have locked the
        # request it was checked against.
        await self._adapter.answer_command(
            cmd,
            with_way_back(
                reply,
                way_back_to_switch(
                    self._adapter.dashboard_base_url,
                    self._bridge_id if linked_here else None,
                ),
            ),
        )

    async def _handle_inbound_command(self, cmd: InboundCommand) -> None:
        # Reported as its sender's, a room made for its channel included.
        await CollaborationCore._attribute_sender(self, cmd.sender_id, from_app=False)
        if cmd.channel_type == "lobby":
            if not (
                await CollaborationCore._stops_an_agent_in_own_buddy_room(self, cmd)
                or await CollaborationCore._lobby_command_allowed(self, cmd)
            ):
                return
            reached = await self._remember_lobby_sender(cmd.sender_id, cmd.sender_name)
            if reached is not None:
                await self._tell_command_limit_reached(cmd, reached)
                return
        if cmd.command in ACCOUNT_COMMANDS:
            await self._handle_account_command(cmd)
            return
        if cmd.channel_type == "lobby":
            room_ids = await self._buddy_room_for_command(cmd)
            if room_ids is None:
                return
        else:
            room_ids = self._channel_to_room.get(cmd.channel_id)
        if room_ids is None:
            lock = self._channel_locks.setdefault(cmd.channel_id, asyncio.Lock())
            async with lock:
                room_ids = self._channel_to_room.get(cmd.channel_id)
                if room_ids is None:
                    try:
                        room_ids = await self._create_room_for_channel(
                            channel_id=cmd.channel_id,
                            channel_type=cmd.channel_type,
                            acting_sender_id=cmd.sender_id,
                            agent_name=cmd.agent_name,
                            sender_name=cmd.sender_name,
                            channel_name=cmd.channel_name,
                            inviting_an_agent=cmd.command == "invite-agent",
                        )
                    except BridgeLimitReached as reached:
                        await self._tell_command_limit_reached(cmd, reached)
                        return
            if room_ids is None:
                await self._tell_command_served_elsewhere(cmd)
                return
        room_id, transport_room_id = room_ids

        try:
            human_actor = await self._ensure_human_in_room(
                external_user_id=cmd.sender_id,
                external_username=cmd.sender_name,
                room_id=room_id,
                transport_room_id=transport_room_id,
            )
        except BridgeLimitReached as reached:
            await self._tell_command_limit_reached(cmd, reached)
            return
        if human_actor is None:
            return

        # Where the command's result should thread. A command typed inside an
        # existing thread must thread under that thread's ROOT post (root_id) —
        # the command post itself is a mid-thread reply and a reply cannot be a
        # Mattermost RootId. A top-level command starts its own thread, rooted
        # at the command post (message_ref).
        thread_root_post = cmd.root_id or cmd.message_ref
        existing_root: str | None = None
        if thread_root_post is not None:
            existing_root = await self._event_for_external_post(thread_root_post)

        content: dict[str, object] = {
            "command": cmd.command,
            "args": self._adapter.translate_inbound(cmd.args),
            "user_id": human_actor.transport_user_id,
            "user_name": cmd.sender_name,
        }
        # If the thread root is already bridged, relate the command event to it
        # so the result threads onto the existing room root (which resolves
        # back to a valid Mattermost root post). Otherwise the command event
        # itself anchors the thread (mapping recorded below).
        if existing_root is not None:
            content["m.relates_to"] = {
                "rel_type": "m.thread",
                "event_id": existing_root,
            }

        # A command post the platform delivers again (`_post_source`) is
        # written, and so run, once. One without a post id cannot be told
        # apart from another, and is written each time.
        derived_from = (
            contextlib.nullcontext()
            if cmd.message_ref is None
            else writes_derived_from(
                human_actor.client_id,
                _post_source(self._bridge_id, cmd.channel_id, cmd.message_ref),
            )
        )
        try:
            with derived_from:
                event_id = await human_actor.send_event(
                    transport_room_id, "com.switch.command", content
                )
        except MessageRefused as refused:
            await self._tell_command_refused(cmd, refused, transport_room_id)
            return
        except RoomReadOnly as refused:
            logger.warning(
                "Command %s from %s in channel %s not run: the room is %s",
                cmd.command,
                cmd.sender_name,
                cmd.channel_id,
                refused.state,
            )
            await self._answer_channel_command(cmd, _read_only_notice(refused))
            return
        except TransportError as exc:
            logger.error(
                "Failed to bridge command %s into %s: %s",
                cmd.command,
                transport_room_id,
                exc,
            )
            return

        # No bridged room event for the thread root yet: map the command event
        # to it so a result threaded under the command resolves back to a valid
        # Mattermost root post (the command post for a top-level command, or the
        # thread root for an in-thread command whose root we hadn't recorded).
        if existing_root is None and thread_root_post is not None:
            # Anchor in memory before the DB write: the write awaits a query that
            # yields the loop, and a fast reply (e.g. !help) relayed in that gap
            # would miss the row and land at the channel root. Popped on commit.
            self._prerecord_message_map(event_id, thread_root_post)
            try:
                await self._record_message_map(
                    external_channel_id=cmd.channel_id,
                    transport_event_id=event_id,
                    external_post_id=thread_root_post,
                )
            finally:
                self._pending_message_maps.pop(event_id, None)

    async def _buddy_room_for_command(
        self, cmd: InboundCommand
    ) -> tuple[str, str] | None:
        """The room a command typed in the app's direct chat runs in: the
        room that chat already is, the sender's room with their switch-buddy.
        None when it runs nowhere, having answered the sender with the lobby
        notice.

        Only a room the sender's linked Switch account owns (`_owns_room`),
        and there each command's own rules apply as in any room. A direct
        chat with no room yet gets none from a command, since only a message
        makes the buddy room (`_buddy_dm_room`), and Start is only ever the
        hello. A command is answered every time, since it was run on purpose,
        up to `LOBBY_COMMANDS_PER_MINUTE` a minute (`_lobby_command_allowed`)
        and as far as `may_greet` allows (`_lobby_notice_allowed_today`).
        Where the adapter caps a day's notices (`lobby_notices_per_day`), a
        sender is answered at most once in its `lobby_notice_every_seconds`
        as well (`_lobby_notice_due`), so one stranger typing commands cannot
        spend the day's cap for everyone else.

        That holds for a command on an agent change (`CONFIRM_COMMAND`) too,
        typed or pressed on its notice: the notice is posted in the agent's
        owner's own buddy room, and anyone else could read what it asks.

        Even in their own buddy room, a command that would change who or what
        is in it (`BUDDY_CHAT_REFUSED_COMMANDS`) is refused, and the sender
        told why."""
        rooms = self._channel_to_room.get(cmd.channel_id)
        if (
            rooms is None
            or cmd.command == "start"
            or not await self._owns_room(cmd.sender_id, rooms[0])
        ):
            answered = (
                await self._lobby_notice_allowed_today(cmd.sender_id)
                if self._adapter.lobby_notices_per_day is None
                else await self._lobby_notice_due(cmd.sender_id)
            )
            if answered:
                await self._adapter.admin_message(
                    cmd.channel_id,
                    self._adapter.lobby_notice(cmd.command),
                    cmd.root_id or cmd.message_ref,
                )
            return None
        if cmd.command in BUDDY_CHAT_REFUSED_COMMANDS:
            logger.info(
                "Refused %s from %s in buddy chat %s: a buddy chat takes no "
                "room changes",
                cmd.command,
                cmd.sender_name,
                cmd.channel_id,
            )
            await self._adapter.admin_message(
                cmd.channel_id, BUDDY_CHAT_REFUSAL, cmd.root_id or cmd.message_ref
            )
            return None
        return rooms

    async def _is_buddy_chat(self, channel_id: str) -> bool:
        """Whether `channel_id` is the app's direct chat with someone, which is
        their room with their switch-buddy and takes no other agent
        (`BUDDY_CHAT_REFUSED_COMMANDS`): an Invite button is neither drawn
        nor taken there."""
        return await self._adapter.get_channel_type(channel_id) == "lobby"

    async def _owns_room(self, sender_id: str, room_id: str) -> bool:
        """Whether the workspace member the chat account `sender_id` is linked
        to (`_linked_member`) owns `room_id`. Never for a room nobody owns, or
        for a sender linked to no member, or to more than one."""
        person = await self._linked_member(sender_id)
        if person is None:
            return False
        return await self._room_owner(room_id) == person

    async def _room_owner(self, room_id: str) -> str | None:
        """The Switch user who owns `room_id`, or None for a room nobody owns
        or that is gone."""
        async with tenant_session(
            self._session_factory, await self._room_tenant(room_id)
        ) as session:
            room = await self._room_store.get(session, room_id)
        return room.owner_id if room is not None else None

    async def _let_go_of_lobby_room(
        self, channel_id: str, room_ids: tuple[str, str]
    ) -> None:
        """Unlink the app's direct chat `channel_id` from a room that isn't its
        sender's, so the chat is theirs again. The room stays, as a room of
        Switch alone, with everything said in it; one that is gone only stops
        being looked for."""
        lock = self._channel_locks.setdefault(channel_id, asyncio.Lock())
        async with lock:
            if self._channel_to_room.get(channel_id) != room_ids:
                return
            gone = await self._room_is_gone(room_ids[0])
            if not gone:
                await self._room_service.unlink_bridge_from_room(room_ids[0])
            self.remove_room_mapping(*room_ids)
        logger.warning(
            "%s direct chat %s is no longer linked to room %s: %s",
            self._adapter.platform_name,
            channel_id,
            room_ids[0],
            "the room is gone"
            if gone
            else "its owner is no longer a workspace member linked to the chat",
        )

    async def _room_is_gone(self, room_id: str) -> bool:
        async with tenant_session(
            self._session_factory, await self._room_tenant(room_id)
        ) as session:
            return await self._room_store.get(session, room_id) is None

    async def _owner_from_platform_account(
        self, external_user_id: str | None, channel_id: str
    ) -> str | None:
        """The Switch user who linked the platform account `external_user_id`,
        to own a room that account brought Switch into. None when the platform
        did not say who, nobody has linked the account, or more than one
        person has, since then nobody can tell which of them it was.

        Only claimants who still belong to the bridge's workspace count: a
        former member who linked the account doesn't own a room in a
        workspace they've left.

        A room left without an owner is changed only by admins, so the cases
        someone may ask about (an unlinked or shared account) are logged with
        the reason. A platform that never says who added Switch is expected,
        and only noted at debug level."""
        if external_user_id is None:
            logger.debug(
                "Channel %s gets a room with no owner: the platform did not say "
                "who added Switch",
                channel_id,
            )
            return None
        users = UserStore()
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            account = await self._external_user_store.get_by_external_id(
                session, self._bridge_id, external_user_id
            )
            claimants: list[str] = []
            if account is not None:
                for user_id in await self._external_user_store.claimant_ids(
                    session, account.id
                ):
                    role = await users.effective_tenant_role(
                        session, self._bridge_tenant_id, user_id
                    )
                    if role is not None:
                        claimants.append(user_id)
        if len(claimants) == 1:
            return claimants[0]
        logger.warning(
            "Channel %s gets a room with no owner, so only the operator can "
            "change it: %s",
            channel_id,
            "the account that added Switch is not linked to a Switch user in "
            "this workspace"
            if not claimants
            else f"{len(claimants)} Switch users have linked the account that "
            "added Switch, so it is not clear which one did",
        )
        return None

    async def _handle_agent_joined_channel(self, join: InboundAgentJoin) -> None:
        lock = self._channel_locks.setdefault(join.channel_id, asyncio.Lock())
        async with lock:
            await self._handle_agent_joined_channel_locked(join)

    async def _handle_agent_joined_channel_locked(self, join: InboundAgentJoin) -> None:
        logger.debug("Handling agent join to channel %s", join.channel_id)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            agent = await self._agent_store.get_by_name(session, join.agent_name)
        if agent is None:
            # Agent joins can arrive for a name we no longer recognise (e.g. a
            # stale bot->agent mapping in the adapter for a deleted agent). Skip
            # it rather than letting room provisioning fail on an unknown agent
            # name downstream.
            logger.warning(
                "Ignoring agent join for unknown agent '%s' on channel %s",
                join.agent_name,
                join.channel_id,
            )
            return
        existing = self._channel_to_room.get(join.channel_id)
        if existing is not None:
            logger.debug("Room already exist, add %s to channel", join.agent_name)
            room_id, _ = existing
            if join.adder_unknown and not await self._takes_unnamed_add(
                agent, existing, join.channel_id
            ):
                return
            try:
                await self._room_service.add_agents_to_room(
                    room_id, agent_names=[join.agent_name], added_by_kind="system"
                )
            except IntegrityError:
                # Deleted since it was read above, on another process or by a
                # request here: there is no agent left to add.
                async with tenant_session(
                    self._session_factory, self._bridge_tenant_id
                ) as session:
                    if await self._agent_store.get_by_name(session, join.agent_name):
                        raise
                logger.warning(
                    "Agent '%s' was deleted while its join to channel %s was "
                    "handled; not added to its room",
                    join.agent_name,
                    join.channel_id,
                )
            return

        if join.adder_unknown:
            logger.info(
                "Ignoring agent %s added to channel %s by someone %s doesn't "
                "name: no room is bridged to the channel",
                join.agent_name,
                join.channel_id,
                self._adapter.platform_name,
            )
            return
        await self._create_room_for_channel(
            channel_id=join.channel_id,
            channel_type=join.channel_type,
            acting_sender_id=join.added_by_external_user_id,
            agent_name=join.agent_name,
            channel_name=join.channel_name,
            added_by_external_user_id=join.added_by_external_user_id,
        )

    async def _takes_unnamed_add(
        self, agent: Agent, room_ids: tuple[str, str], channel_id: str
    ) -> bool:
        """Whether the room takes in `agent`, whose own account someone the
        platform doesn't name added to its channel: only where anyone may
        address the agent there (`unnamed_inviter_may_invite`). Otherwise the
        room is told the agent isn't in, with an Invite for it that someone
        it takes requests from can press.

        An agent already in the room (Switch added its account itself) and a
        room that takes no posts take nothing, and are told nothing."""
        room_id, transport_room_id = room_ids
        async with self._session_factory() as session:
            room = await self._room_store.get(session, room_id)
            if room is None or agent.id in await self._room_store.get_agent_ids(
                session, room_id
            ):
                return False
            state = read_only_state(room)
            if state is not None:
                logger.info(
                    "Not taking agent %s into room %s, whose account was added "
                    "to channel %s: the room is %s",
                    agent.name,
                    room_id,
                    channel_id,
                    state,
                )
                return False
            if await unnamed_inviter_may_invite(
                self._invite_resolver(), session, target=agent, room_id=room_id
            ):
                return True
        platform = self._adapter.platform_name
        label = agent_label_with_identifier(agent.display_name, agent.name)
        text = (
            f"**{label}** was added to this channel in {platform}, but "
            f"{platform} doesn't say by whom, so it isn't in this room yet and "
            "can't see what's said here. Someone it takes requests from can "
            "invite it."
        )
        tenant_id = await self._room_tenant(room_id)
        admin = self._admin_actor(tenant_id)
        if admin is None:
            logger.error(
                "Telling channel %s that agent %s isn't in its room without an "
                "Invite button: no admin client is running for tenant %s",
                channel_id,
                agent.name,
                tenant_id,
            )
            await self._adapter.admin_message(
                channel_id, text, message_type=AdminMessageType.ABSENT_AGENT
            )
            return False
        with tenant_scope(tenant_id):
            await admin.send_admin(
                transport_room_id,
                text,
                message_type=AdminMessageType.ABSENT_AGENT,
                thread_root_id=None,
                extra_content=invite_offers_content(
                    [offer_for(agent, message_id=None)]
                ),
            )
        return False

    def _invite_resolver(self) -> AddressingResolver:
        """The addressing rule as an invite from this bridge is judged by."""
        return AddressingResolver(
            room_store=self._room_store,
            room_role_store=RoomRoleStore(),
            client_store=self._client_store,
            agent_store=self._agent_store,
            external_user_store=self._external_user_store,
            live_connection_ids=self._connections.live_connection_ids,
        )

    async def _handle_app_joined_channel(self, join: InboundAppJoin) -> None:
        """The bridge app itself was added to a channel. Auto-create the room
        immediately so the channel is bridged from the moment of invite — even
        if no agent can be associated (see _create_room_for_channel)."""
        lock = self._channel_locks.setdefault(join.channel_id, asyncio.Lock())
        async with lock:
            if self._channel_to_room.get(join.channel_id) is not None:
                logger.debug(
                    "App joined channel %s but room already exists", join.channel_id
                )
                # Added back to a channel it had left: whoever came and went
                # meanwhile was not seen.
                self._sync_members_soon([join.channel_id])
                return
            await self._create_room_for_channel(
                channel_id=join.channel_id,
                channel_type=join.channel_type,
                acting_sender_id=join.added_by_external_user_id,
                channel_name=join.channel_name,
                added_by_external_user_id=join.added_by_external_user_id,
                app_joined=True,
            )

    async def _handle_channel_migrated(self, old_id: str, new_id: str) -> None:
        """The platform reissued a channel's id: move the room onto the new one.

        Only the id changes — it is the same conversation, with the same people
        and the same history — so the room follows it rather than a second room
        being created beside it. Without this the room stays bound to an id
        nothing arrives from again, while sends keep working because the
        platform forwards them: the bridge looks alive and is deaf.
        """
        lock = self._channel_locks.setdefault(old_id, asyncio.Lock())
        async with lock:
            # Reached from the adapter's own task rather than through
            # `_traced`, so nothing is bound: this is one unit of work for one
            # bridge, and it binds that bridge's tenant to find its room.
            async with tenant_session(
                self._session_factory, self._bridge_tenant_id
            ) as session:
                room = await self._room_store.get_by_external_channel(
                    session, self._bridge_id, old_id
                )
                if room is None:
                    logger.info(
                        "Channel %s migrated to %s but no room is bound to it",
                        old_id,
                        new_id,
                    )
                    return
                occupant = await self._room_store.get_by_external_channel(
                    session, self._bridge_id, new_id
                )
                if occupant is not None:
                    # The unique index would reject the update anyway. Report it
                    # rather than leaving both rooms looking correct: one of them
                    # is bound to an id that is now dead.
                    logger.error(
                        "Channel %s migrated to %s, but room %s is already bound "
                        "to %s. Room %s is left on the old id and will not "
                        "receive anything from the chat",
                        old_id,
                        new_id,
                        occupant.id,
                        new_id,
                        room.id,
                    )
                    return
            async with tenant_session(self._session_factory, room.tenant_id) as session:
                await self._room_store.update_external_channel(session, room.id, new_id)
                await session.commit()

            self._channel_to_room.pop(old_id, None)
            self.add_room_mapping(
                room.id, room.transport_room_id, new_id, room.tenant_id
            )
            logger.warning(
                "Re-pointed room %s from channel %s to %s after the platform "
                "reissued the id",
                room.id,
                old_id,
                new_id,
            )

        await self._adapter.admin_message(
            new_id,
            "This chat has been given a new id by the platform. Its Switch room "
            "has been moved onto it, so messages here reach the agents again.",
        )

    # ── Taken back on the platform ───────────────────────────────────────────

    async def _handle_reaction(self, event: InboundReaction) -> None:
        """A reaction added to a post or taken off it: counted in product
        telemetry (`message_reaction`) and nothing else, as the person who
        reacted when their chat account is linked. Never fails the bridge: a
        lookup that goes wrong costs the event its `on`, not the reaction. A
        channel no room is bridged to is not Switch's, so nothing is counted."""
        telemetry = getattr(self, "_telemetry", None)
        if telemetry is None or not telemetry.enabled:
            return
        if event.channel_id not in self._channel_to_room:
            return
        reaction = reaction_of(event.reaction, custom=event.custom)
        on, origin = await self._whose_post(event.channel_id, event.message_ref)
        person = await self._linked_person(event.sender_id)
        emit_safely_as(
            telemetry,
            "message_reaction",
            # No platform says whether a reaction came from an app, so a
            # reaction is always counted as the chat account's.
            Attribution(
                source="messaging_app",
                person=person,
                chat_account=self._counted_chat_account(event.sender_id),
            ),
            {
                "bridge_platform": normalise_platform(self._bridge_type),
                "reaction": reaction.name,
                "sentiment": reaction.sentiment,
                "change": "added" if event.added else "removed",
                "on": on,
                "agent_origin": origin,
            },
        )

    async def _whose_post(
        self, channel_id: str, message_ref: str
    ) -> tuple[str, str | None]:
        """Whose post `message_ref` is, for `message_reaction`: an agent's
        (with where the agent came from), a person's, a `bot`'s (an
        integration's, or one of Switch's own notices), or `unknown` for a
        post the bridge has no record of or could not read."""
        room_id = self._channel_to_room[channel_id][0]
        try:
            async with tenant_session(
                self._session_factory, await self._room_tenant(room_id)
            ) as session:
                mapping = await self._bridge_message_map_store.get_by_external_post_id(
                    session, self._bridge_id, message_ref
                )
                if mapping is None:
                    return "unknown", None
                post = (
                    await session.execute(
                        select(Message.sender_client_id, Message.content).where(
                            Message.transport_event_id == mapping.transport_event_id
                        )
                    )
                ).first()
                if post is None or post.sender_client_id is None:
                    return "unknown", None
                client_type = (
                    await session.execute(
                        select(Client.type).where(Client.id == post.sender_client_id)
                    )
                ).scalar_one_or_none()
                if client_type == AGENT_CLIENT_TYPE:
                    agent_id = (
                        await session.execute(
                            select(Agent.id).where(
                                Agent.client_id == post.sender_client_id
                            )
                        )
                    ).scalar_one_or_none()
                    if agent_id is None:
                        return "agent", "unknown"
                    return "agent", (await agent_origins(session, [agent_id]))[agent_id]
                if client_type in (HUMAN_CLIENT_TYPE, _MEMBER_CLIENT_TYPE):
                    if (post.content or {}).get(SENDER_IS_APP_MARKER) is True:
                        return "bot", None
                    return "person", None
                return ("bot", None) if client_type is not None else ("unknown", None)
        except Exception:
            logger.warning(
                "Could not read whose post a reaction in channel %s is on; it is "
                "reported as unknown.",
                _log_id(channel_id),
                exc_info=True,
            )
            return "unknown", None

    async def _handle_post_refused(self, event: InboundPostRefused) -> None:
        """The platform took a post and has since said it never delivered it:
        tell the room, under the message and addressed to the agent that
        wrote it, as a post refused outright is told
        (`_tell_room_relay_failed`). Nothing is posted to the platform in its
        place.

        Told once for each room message, however often the platform reports
        it, on whichever process hears it, and however many parts of a split
        message fail: a receipt for the message is claimed before the room is
        told, marked handled once the room knows, and given back when it
        doesn't, so a later report of it tells the room then."""
        mapping = await self._refused_post_mapping(event)
        if mapping is None:
            return
        channel_id = mapping.external_channel_id
        rooms = self._channel_to_room.get(channel_id)
        if rooms is None:
            logger.error(
                "[BRIDGE-OUT] %s says post %s in channel %s never arrived, but "
                "the channel has no room any more to tell",
                self._adapter.platform_name,
                event.message_ref,
                channel_id,
            )
            return
        room_id, transport_room_id = rooms
        async with tenant_session(
            self._session_factory, await self._room_tenant(room_id)
        ) as session:
            row = await self._message_store.get_by_transport_event_id(
                session, mapping.transport_event_id
            )
        if row is None:
            logger.error(
                "[BRIDGE-OUT] %s says post %s in channel %s never arrived, but "
                "its room message %s is gone, so the room is not told",
                self._adapter.platform_name,
                event.message_ref,
                channel_id,
                mapping.transport_event_id,
            )
            return
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            receipt = await self._receipts.claim(
                session,
                platform=self._bridge_type,
                external_event_id=(
                    f"{self._bridge_id}\x1fpost_refused\x1f{mapping.transport_event_id}"
                ),
            )
            if receipt is None:
                logger.info(
                    "[BRIDGE-OUT] post %s in channel %s never arrived either; "
                    "the room was told about message %s already",
                    event.message_ref,
                    channel_id,
                    mapping.transport_event_id,
                )
                return
            await session.commit()
            receipt_id = receipt.id
        logger.warning(
            "[BRIDGE-OUT] %s took post %s in channel %s and then said it never "
            "arrived: %s",
            self._adapter.platform_name,
            event.message_ref,
            channel_id,
            event.reason,
        )
        name = self._adapter.escape_label_for_body(row.sender_name or "Switch")
        whose = (
            f"{name}'s message"
            if mapping.external_post_id == event.message_ref
            else f"Part of {name}'s message"
        )
        told = False
        try:
            told = await self._tell_room_relay_failed(
                channel_id,
                TransportMessage(
                    room_id=transport_room_id,
                    event_id=row.transport_event_id,
                    sender=row.sender_id,
                    # A timestamp, though the model declares a str.
                    timestamp=int(cast("datetime", row.sent_at).timestamp() * 1000),
                    content=dict(row.content),
                    seq=row.seq,
                    body=row.body or "",
                    sender_name=row.sender_name,
                    thread_root_id=row.thread_root_event_id,
                ),
                about_event_id=row.transport_event_id,
                what="late",
                body=(
                    f"⚠️ {whose} didn't reach {self._adapter.platform_name} after "
                    f"all, so people there can't see it: {event.reason} Until "
                    "someone writes there again, Switch won't repeat this notice."
                ),
            )
        finally:
            async with tenant_session(
                self._session_factory, self._bridge_tenant_id
            ) as session:
                if told:
                    await self._receipts.mark_handled(session, receipt_id=receipt_id)
                    await self._receipts.prune(session)
                else:
                    await self._receipts.release(session, receipt_id=receipt_id)
                await session.commit()
        if not told:
            logger.error(
                "[BRIDGE-OUT] the room of channel %s couldn't be told that %s "
                "never arrived; the next report of it tries again",
                channel_id,
                mapping.transport_event_id,
            )

    async def _refused_post_mapping(
        self, event: InboundPostRefused
    ) -> BridgeMessageMap | None:
        """The record of which room message the refused post (or a further
        part of it) carried, waiting up to `_POST_REFUSED_MAP_WAIT_SECONDS`
        for it: the platform can report a post before the send that made it
        has been settled. None, logged as an error, when it never appears or
        names a post in another channel. A report that names no channel goes
        by the record's."""
        deadline = time.monotonic() + _POST_REFUSED_MAP_WAIT_SECONDS
        while True:
            async with tenant_session(
                self._session_factory, self._bridge_tenant_id
            ) as session:
                mapping = await self._bridge_message_map_store.get_by_external_post_id(
                    session, self._bridge_id, event.message_ref
                )
            if mapping is not None:
                break
            if time.monotonic() >= deadline:
                logger.error(
                    "[BRIDGE-OUT] %s says post %s in channel %s never arrived, "
                    "and no room message was recorded as that post within "
                    "%.0fs (a notice Switch posted there on its own has none), "
                    "so no room is told: %s",
                    self._adapter.platform_name,
                    event.message_ref,
                    event.channel_id,
                    _POST_REFUSED_MAP_WAIT_SECONDS,
                    event.reason,
                )
                return None
            await asyncio.sleep(_POST_REFUSED_MAP_POLL_SECONDS)
        if (
            event.channel_id is not None
            and mapping.external_channel_id != event.channel_id
        ):
            logger.error(
                "[BRIDGE-OUT] %s says post %s in channel %s never arrived, but "
                "that post was recorded in channel %s, so no room is told",
                self._adapter.platform_name,
                event.message_ref,
                event.channel_id,
                mapping.external_channel_id,
            )
            return None
        return mapping

    async def _handle_message_deleted(self, event: InboundMessageDeleted) -> None:
        """A post was deleted on the platform: delete the room's copy of it.

        Only a post a person wrote there (`PlatformDeletions.find_post`); one
        the bridge posted for a message written in Switch is left alone, and so
        is a post the bridge never relayed."""
        room_ids = self._channel_to_room.get(event.channel_id)
        if room_ids is None:
            return
        room_id = room_ids[0]
        async with (
            tenant_session(
                self._session_factory, await self._room_tenant(room_id)
            ) as session,
            session.begin(),
        ):
            message = await self._platform_deletions.find_post(
                session,
                bridge_id=self._bridge_id,
                room_id=room_id,
                external_post_id=event.message_ref,
            )
            if message is None:
                logger.debug(
                    "[BRIDGE-IN] %s deleted in channel %s carries no message "
                    "written there; nothing to delete",
                    event.message_ref,
                    event.channel_id,
                )
                return
            deleted = await self._platform_deletions.delete_post(session, message)
        logger.info(
            "[BRIDGE-IN] %s was deleted in channel %s: deleted %d message(s) "
            "from room %s",
            event.message_ref,
            event.channel_id,
            len(deleted.event_ids),
            room_id,
        )

    async def _handle_message_edited(self, event: InboundMessageEdited) -> None:
        """A post was edited on the platform: the room's copy says the new words
        instead of the old, in place, and nobody is handed it again. An edit
        does not address anyone afresh.

        The edit is admitted first, as a new message is (`_author_actor`): one
        refused leaves the message as it was, and its author is told.

        The new words pass Switch Trust as a new message would. Words it
        refuses are not kept, and nor are the old ones, which the author has
        withdrawn: the message is deleted.

        A post that carries no message a person wrote there (the bridge's own
        posts among them) is looked up first, so its edits never reach Switch
        Trust: they are not a person's words."""
        room_ids = self._channel_to_room.get(event.channel_id)
        if room_ids is None:
            return
        room_id = room_ids[0]
        tenant_id = await self._room_tenant(room_id)
        async with tenant_session(self._session_factory, tenant_id) as session:
            written_there = await self._platform_deletions.find_post(
                session,
                bridge_id=self._bridge_id,
                room_id=room_id,
                external_post_id=event.message_ref,
            )
        if written_there is None:
            logger.debug(
                "[BRIDGE-IN] %s edited in channel %s carries no message "
                "written there; nothing to change",
                event.message_ref,
                event.channel_id,
            )
            return
        content = self._adapter.translate_inbound(event.content)
        async with tenant_session(self._session_factory, tenant_id) as session:
            author = await self._external_user_store.get_by_transport_user_id(
                session, self._bridge_id, written_there.sender_id
            )
            room = await self._room_store.get(session, room_id)
        if author is None or room is None:
            raise RuntimeError(
                f"{event.message_ref} edited in channel {event.channel_id}: its "
                f"room {room_id} or its author {written_there.sender_id} is gone"
            )
        actor = self._author_actor(author)
        try:
            actor.admit_message(content, room.transport_room_id)
        except MessageRefused as edit_refused:
            await self._tell_edit_refused(event, room, author, actor, edit_refused)
            return
        actor.edit_refusal_told = False
        check = await check_message(
            self._trust_client,
            self._session_factory,
            tenant_id=tenant_id,
            role="user",
            content=content,
            room_id=room_id,
            agent=None,
        )
        refused = check.blocked or (
            check.outcome == "redacted" and check.redacted_content is None
        )
        if check.redacted_content is not None:
            content = check.redacted_content
        annotation = trust_annotation(check)
        if annotation is not None:
            content = f"{content}\n\n{annotation}"
        async with (
            tenant_session(self._session_factory, tenant_id) as session,
            session.begin(),
        ):
            message = await self._platform_deletions.find_post(
                session,
                bridge_id=self._bridge_id,
                room_id=room_id,
                external_post_id=event.message_ref,
            )
            if message is None:
                logger.debug(
                    "[BRIDGE-IN] %s edited in channel %s was deleted while its "
                    "new text was checked; nothing to change",
                    event.message_ref,
                    event.channel_id,
                )
                return
            if refused:
                await self._platform_deletions.delete_post(session, message)
            else:
                await self._platform_deletions.replace_text(
                    session, message, content, edited_at_ms=int(time.time() * 1000)
                )
        if refused:
            logger.warning(
                "[BRIDGE-IN] %s was edited in channel %s and Switch Trust refused "
                "the new text (outcome=%s, policy=%s): its message is deleted "
                "from room %s",
                event.message_ref,
                event.channel_id,
                check.outcome,
                check.policy_id,
                room_id,
            )
            return
        logger.info(
            "[BRIDGE-IN] %s was edited in channel %s: its message in room %s "
            "now says the new text",
            event.message_ref,
            event.channel_id,
            room_id,
        )

    def _author_actor(self, author: ExternalUser) -> HumanActor:
        """The running actor of an edit's author. An edit is admitted as a new
        message is: held to the length limit, and drawn from the same
        allowance, since an edit costs a Switch Trust check and a rewrite of
        every agent's copy as a message does."""
        actor = self._client_lifecycle.get(author.client_id)
        if actor is None:
            raise RuntimeError(
                f"The human actor {author.client_id} of {author.external_user_id} "
                f"on bridge {self._bridge_id} is not running here, so its edit "
                "cannot be held to its allowance"
            )
        return cast(HumanActor, actor)

    async def _tell_edit_refused(
        self,
        event: InboundMessageEdited,
        room: Room,
        author: ExternalUser,
        actor: HumanActor,
        refused: MessageRefused,
    ) -> None:
        """Tell the author why their edit was not applied: once for a run of
        edits refused for pace, until a message or edit of theirs is admitted
        again, and for each one refused for its length.

        Edits keep their own record of whether the author was told
        (`HumanActor.edit_refusal_told`), rather than the allowance's
        `SendRateLimited.first`, which messages and edits share: an author
        told a message was refused would otherwise never hear that an edit in
        the same run was."""
        logger.warning(
            "[BRIDGE-IN] edit of %s by %s not applied in room %s: %s",
            event.message_ref,
            author.external_username,
            room.id,
            refused.reason,
        )
        if isinstance(refused, SendRateLimited):
            if actor.edit_refusal_told:
                return
            actor.edit_refusal_told = True
        notice_for = InboundMessage(
            channel_id=event.channel_id,
            channel_type=cast(ChannelType, room.channel_type or "channel_public"),
            sender_id=author.external_user_id,
            sender_name=author.external_username,
            content=event.content,
            message_ref=event.message_ref,
        )
        await self._post_sender_notice(
            notice_for,
            f"🚫 Your edit was not applied; the room still has your message as "
            f"it was. {refused}",
            AdminMessageType.MESSAGE_REFUSED,
        )

    @contextlib.asynccontextmanager
    async def _unlinked_if_gone(
        self, channel_id: str, *, counted: bool
    ) -> AsyncIterator[None]:
        """A post the platform refused because its channel is gone unlinks the
        room (`_unlink_gone_channel`), as the platform's own archive event
        would have: that event can be missed (the app predates subscribing to
        it, or no pod was listening), a channel the app was removed from sends
        none, and without this every later message fails the same way.

        `counted`: whether the post ran under `_counted_outbound`, which
        leaves a refusal like this to be counted here if it is not unlinked."""
        try:
            yield
        except Exception as exc:
            # A multi-file post that failed is judged by what failed it.
            refused = exc.__cause__ if isinstance(exc, RelayFailed) else exc
            if refused is None or not refused_as_gone(self._adapter, refused):
                raise
            if not await self._unlink_gone_channel(channel_id, refused):
                if counted:
                    self._count_outbound_error(refused)
                raise

    async def _unlink_gone_channel(self, channel_id: str, exc: BaseException) -> bool:
        """Unlink the room of a channel the platform refused a send to as gone
        (`PlatformAdapter.refused_as_gone`); whether the room is now unlinked
        from it.

        Unless the refusal can only mean gone (`gone_for_certain`), only a
        channel told it was connected to Switch, which the app has posted in
        (a channel bound before that notice existed has a row but was never
        told, and does not count):
        one it never got into, such as a private channel nobody has added the
        app to yet, is answered the same, and is not gone. A direct room or a
        chat opened from Switch is never told, so it is unlinked on a certain
        refusal alone. The adapter is then asked again (`confirm_gone`), for
        a platform whose refusal can also mean something passing."""
        if not refused_as_gone(self._adapter, exc) or (
            channel_id not in self._channel_to_room
        ):
            return False
        if not gone_for_certain(self._adapter, exc):
            async with tenant_session(
                self._session_factory, self._bridge_tenant_id
            ) as session:
                reached = await self._channel_connection_notice_store.get(
                    session, self._bridge_id, channel_id
                )
            # A row with `predates_notice` was written for a channel bound
            # before the notice existed: it was never told, so the row is no
            # sign the app ever posted there.
            if reached is None or reached.predates_notice:
                return False
        if not await self._adapter.confirm_gone(channel_id, exc):
            logger.warning(
                "[BRIDGE-OUT] %s refused a post to channel %s as gone, but does "
                "not say so when asked again; keeping the room linked",
                self._adapter.platform_name,
                channel_id,
            )
            return False
        await self._unlink_channel(channel_id, deleted=False, how="gone")
        return True

    async def _handle_channel_removed(self, event: InboundChannelRemoved) -> None:
        """A channel was deleted or archived on the platform: its room is
        unlinked from it (`_unlink_channel`)."""
        await self._unlink_channel(
            event.channel_id,
            deleted=event.deleted,
            how="deleted" if event.deleted else "archived",
        )

    async def _unlink_channel(
        self,
        channel_id: str,
        *,
        deleted: bool,
        how: Literal["deleted", "archived", "gone"],
    ) -> None:
        """Unlink a channel's room from it, keep it as a room of Switch alone,
        and say so in the room.

        A deleted channel takes every message of its room with it, whoever
        wrote them: the room was the channel's copy, and a room has one
        channel. Any other takes none, since the channel can come back: only
        the link goes, as when someone unlinks the room by hand, and linking
        it again later relays from then on."""
        lock = self._channel_locks.setdefault(channel_id, asyncio.Lock())
        async with lock:
            room_ids = self._channel_to_room.get(channel_id)
            if room_ids is None:
                return
            room_id, transport_room_id = room_ids
            tenant_id = await self._room_tenant(room_id)
            removed = 0
            if deleted:
                removed = await self._platform_deletions.delete_room_messages(
                    self._session_factory, tenant_id, room_id
                )
            with tenant_scope(tenant_id):
                await self._room_service.unlink_bridge_from_room(room_id)
        self._room_service.room_changed(tenant_id, room_id)
        platform = self._adapter.platform_name
        logger.warning(
            "Channel %s %s on %s: room %s is no longer linked to it on bridge %s%s",
            channel_id,
            "is gone" if how == "gone" else f"was {how}",
            platform,
            room_id,
            self._bridge_id,
            f", and its {removed} message(s) were deleted" if deleted else "",
        )
        why = (
            f"{platform} says the channel is gone or the Switch app was removed from it"
            if how == "gone"
            else f"the channel was {how}"
        )
        body = (
            f"⚠️ This room is no longer linked to its {platform} channel: {why}. "
            "It carries on as a Switch room, and can be linked to a channel again."
        )
        try:
            await notice_poster(self._client_lifecycle)(
                tenant_id, transport_room_id, body
            )
        except Exception:
            logger.warning(
                "Could not tell room %s it is no longer linked to channel %s",
                room_id,
                channel_id,
                exc_info=True,
            )

    # ── Auto-room creation ────────────────────────────────────────────────────

    async def _adopt_existing_room(self, channel_id: str) -> tuple[str, str] | None:
        """If a room already exists in the DB for this channel on this bridge,
        register it in the in-memory map and return its (room_id,
        transport_room_id). Returns None if no such room exists. Idempotent."""
        stamp = self._next_mapping_stamp()
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            room = await self._room_store.get_by_external_channel(
                session, self._bridge_id, channel_id
            )
        if room is None:
            return None
        if not self._map_as_read(
            stamp, room.id, room.transport_room_id, channel_id, room.tenant_id
        ):
            return None
        logger.debug("Adopted existing room %s for channel %s", room.id, channel_id)
        return (room.id, room.transport_room_id)

    async def _create_room_for_channel(
        self,
        *,
        channel_id: str,
        channel_type: ChannelType,
        acting_sender_id: str | None,
        agent_name: str | None = None,
        sender_name: str | None = None,
        channel_name: str | None = None,
        added_by_external_user_id: str | None = None,
        inviting_an_agent: bool = False,
        app_joined: bool = False,
        agent_ids: list[str] | None = None,
    ) -> tuple[str, str] | None:
        # Callers hold the per-channel lock. Guard against provisioning a
        # duplicate room for a channel that is already (or is being) bridged:
        #  1. Switch is itself provisioning this channel right now — the mapping
        #     is on its way; do not race it with a second room.
        #  2. A room already exists for this channel in the DB (committed by a
        #     concurrent create_room, or present since a prior run but not yet
        #     loaded into the in-memory map). Adopt it instead of creating.
        if channel_id in self._provisioning_channels:
            logger.debug(
                "Skipping auto-room-creation for channel %s: Switch is provisioning it",
                channel_id,
            )
            return self._channel_to_room.get(channel_id)

        existing = await self._adopt_existing_room(channel_id)
        if existing is not None:
            return existing

        # The platform account whose message, command, join or add brought the
        # channel here (None where the platform did not say): on a platform
        # anyone can reach, only a linked member's makes a room.
        if self._adapter.rooms_only_for_linked_members and not (
            await self._room_made_by_a_member(acting_sender_id, channel_id)
        ):
            return None

        # A room another app sees this channel through holds it already: the
        # one this app was just added to takes it over, so moving a channel
        # between two apps of one Slack org is adding the new one to it.
        # Anything else that reaches this app there (a message, a command, an
        # agent joining) leaves the room where it is: the other app is still
        # in the channel, and a second room would split its conversation.
        with tenant_scope(self._bridge_tenant_id):
            elsewhere = await self._room_service.room_for_channel_elsewhere(
                self._bridge_id, channel_id
            )
        if elsewhere is not None:
            if app_joined:
                return await self._take_over_room(elsewhere, channel_id)
            logger.debug(
                "Making no room for %s channel %s: room %s holds it through "
                "bridge %s, another app of the same channel",
                self._bridge_display_name,
                channel_id,
                elsewhere.id,
                elsewhere.bridge_id,
            )
            return None

        rooms_max = self._inbound_limits.auto_rooms_max
        if rooms_max is not None:
            async with tenant_session(
                self._session_factory, self._bridge_tenant_id
            ) as session:
                rooms = len(
                    await self._room_store.get_by_bridge(session, self._bridge_id)
                )
            if rooms >= rooms_max:
                raise BridgeLimitReached(
                    f"This messaging app already has {rooms} rooms in Switch, the "
                    f"most it makes on its own ({rooms_max}), so this channel gets "
                    "no room. A Switch admin can link it to a room by hand, or "
                    "raise BRIDGE_AUTO_ROOMS_MAX."
                )

        if agent_ids is None:
            agent_ids = await self._resolve_agents_for_channel(channel_id, channel_type)
        owner_id = await self._owner_from_platform_account(
            added_by_external_user_id, channel_id
        )

        # A new room with no agents says so. Where no invite can be on its way
        # it says so at once, in the post that tells the channel it is
        # connected, rather than in a second one.
        no_agents = not agent_ids and not inviting_an_agent
        wait_for_an_invite = app_joined and self._adapter.invite_may_follow_the_add()
        one_first_post = (
            no_agents and not wait_for_an_invite and channel_type != "direct"
        )

        bridge_name = self._bridge_display_name
        if channel_type == "direct":
            parts = [p for p in (sender_name, agent_name) if p]
            label = " / ".join(parts) if parts else channel_id[:16]
            name = f"{bridge_name}: {label}"
            description = f"{bridge_name}{DIRECT_ROOM_DESCRIPTION}{label}"
        else:
            channel_label = channel_name or channel_id[:16]
            name = f"{bridge_name}: {channel_label}"
            description = f"Auto-bridged from {bridge_name} channel {channel_label}"

        config = RoomCreateConfig(
            name=name,
            description=description,
            agent_ids=agent_ids,
            channel_type=channel_type,
            bridge_id=self._bridge_id,
            external_channel_id=channel_id,
            # Adopted from a channel that appeared on the platform, not asked
            # for by anyone in Switch.
            created_by_kind="system",
            # Whoever added Switch to the channel owns its room, when the
            # platform says who and they have linked their account; otherwise
            # nobody does, and only the operator changes it.
            owner_id=owner_id,
            named_after_channel=(
                channel_name if channel_type != "direct" and channel_name else None
            ),
            announce_connection=not one_first_post,
        )

        try:
            result = await self._room_service.create_room(config)
        except (IntegrityError, ChannelInUse):
            # Backstop: the (bridge_id, external_channel_id) unique index
            # rejected a concurrent duplicate (room creation reports that as
            # `ChannelInUse`). Adopt the room that won the race.
            logger.warning(
                "Duplicate room creation for channel %s rejected by unique "
                "constraint; adopting existing room",
                channel_id,
            )
            adopted = await self._adopt_existing_room(channel_id)
            if adopted is None:
                logger.error(
                    "Unique constraint rejected room for channel %s but no "
                    "existing room found to adopt",
                    channel_id,
                )
            return adopted
        except Exception:
            logger.exception("Failed to auto-create room for channel %s", channel_id)
            return None
        room = result.room

        self.add_room_mapping(
            room.id, room.transport_room_id, channel_id, room.tenant_id
        )
        logger.info(
            "Auto-created %s room %s for %s channel %s",
            channel_type,
            room.transport_room_id,
            bridge_name,
            channel_id,
        )

        # Not when the room is being made by an invite: the agent is a moment
        # away, and "no agents in it yet" would be the first thing said there.
        if no_agents:
            logger.warning(
                "Auto-created room %s for channel %s has no agents", room.id, channel_id
            )
            if wait_for_an_invite:
                # The join arrives before the invite sent with it: wait, and
                # say nothing if the agent has come.
                self._no_agents_notice_soon(
                    room.id, channel_id, added_by_external_user_id
                )
            elif one_first_post:
                await self._post_first_notice(
                    room.id, channel_id, added_by_external_user_id
                )
            else:
                await self._post_no_agents_notice(
                    room.id, channel_id, added_by_external_user_id
                )

        # Whoever is already in the channel is in the room from the start,
        # not only once they speak.
        self._sync_members_soon([channel_id])
        return (room.id, room.transport_room_id)

    async def _take_over_room(
        self, room: Room, channel_id: str
    ) -> tuple[str, str] | None:
        """This app was added to a channel whose room another app of the same
        channel holds: move the room over, with its people and their links,
        rather than make a second one (`RoomService.take_over_room`).

        A move that fails leaves the room with the other app, which is still
        in the channel, and says so there: the channel would otherwise look
        connected through this app and be answered through the other. One that
        fails part way, once the room is bound here, says that instead.
        """
        with tenant_scope(room.tenant_id):
            try:
                taken = await self._room_service.take_over_room(
                    room.id, bridge_id=self._bridge_id
                )
            except Exception:
                logger.exception(
                    "Could not move room %s from bridge %s onto %s with channel %s",
                    room.id,
                    room.bridge_id,
                    self._bridge_display_name,
                    channel_id,
                )
                await self._say_in_channel(
                    channel_id,
                    "Switch couldn't move this channel's room over to this app, "
                    "so it still runs through the other Switch app here. A "
                    "Switch admin can find why in the server's log.",
                    None,
                )
                return None
            carried, links = await self._carry_people(taken)
        logger.info(
            "Took room %s over from %s with channel %s: %d of %d people and %d "
            "account links carried",
            taken.room_id,
            taken.from_display_name,
            channel_id,
            carried,
            len(taken.people),
            links,
        )
        await self._say_in_channel(
            channel_id,
            "This channel's Switch room now runs through this app instead of "
            f"{taken.from_display_name}. Its agents, history and threads came "
            "with it."
            if taken.complete
            else "This channel's Switch room now runs through this app instead "
            f"of {taken.from_display_name}, but part of the move failed, so "
            "some of it may not work here yet. A Switch admin can find why in "
            "the server's log.",
            None,
        )
        # Anyone in the channel the old app never saw is in the room too.
        self._sync_members_soon([channel_id])
        return (taken.room_id, taken.transport_room_id)

    async def _carry_people(self, taken: TakenOver) -> tuple[int, int]:
        """Bring a taken-over room's people in through this bridge: the same
        accounts, since both apps see one platform, each with the links
        (`ExternalUserClaim`) it had through the old app, so a person stays
        recognised as who they linked themselves to. Then the old app's
        records of them leave the room. Returns how many were brought in and
        how many links came with them.

        Someone this bridge cannot take in (its people limit, a name that is
        an agent's) is left out and said so; the member sync brings in
        whoever it can later.
        """
        carried = links = 0
        for person in taken.people:
            try:
                account = await self.ensure_external_user(
                    external_user_id=person.external_user_id,
                    external_username=person.external_username,
                )
                async with tenant_session(
                    self._session_factory, taken.tenant_id
                ) as session:
                    claimed = await self._external_user_store.carry_claims(
                        session,
                        from_external_user_id=person.id,
                        to_external_user_id=account.id,
                    )
                    for user_id in claimed:
                        await record_audit_event(
                            session,
                            tenant_id=taken.tenant_id,
                            actor_user_id=None,
                            action=AuditAction.BRIDGE_IDENTITY_CLAIMED,
                            target_type="external_user",
                            target_id=account.id,
                            details={
                                "bridge_id": self._bridge_id,
                                "user_id": user_id,
                                "by": "room_moved",
                                "from_bridge_id": taken.from_bridge_id,
                                "from_external_user_id": person.id,
                                "room_id": taken.room_id,
                            },
                        )
                    await session.commit()
                links += len(claimed)
                if await self._ensure_human_in_room(
                    external_user_id=account.external_user_id,
                    external_username=account.external_username,
                    room_id=taken.room_id,
                    transport_room_id=taken.transport_room_id,
                    quiet=True,
                ):
                    carried += 1
            except (BridgeLimitReached, ValueError) as error:
                logger.warning(
                    "Could not bring %s (%s) into room %s through %s: %s",
                    person.external_username,
                    person.external_user_id,
                    taken.room_id,
                    self._bridge_display_name,
                    error,
                )
            except Exception:
                # The room has moved already: one person failing must not
                # leave the rest, and the old app's accounts, where they were.
                logger.exception(
                    "Failed bringing %s (%s) into room %s through %s",
                    person.external_username,
                    person.external_user_id,
                    taken.room_id,
                    self._bridge_display_name,
                )
        await self._room_service.let_go_of_people(
            taken.room_id, bridge_id=taken.from_bridge_id
        )
        return carried, links

    async def _say_in_channel(
        self, channel_id: str, text: str, thread_root_id: str | None
    ) -> None:
        """Post a notice as the app, logging rather than raising when the
        platform will not take it: what it reports has already happened."""
        try:
            await self._adapter.admin_message(channel_id, text, thread_root_id)
        except Exception:
            logger.warning(
                "Could not tell %s channel %s: %s",
                self._bridge_display_name,
                channel_id,
                text,
                exc_info=True,
            )

    async def _post_first_notice(
        self, room_id: str, channel_id: str, added_by: str | None
    ) -> None:
        """A new agentless room's first post: that the channel is connected to
        Switch and that no agent is in its room, together.

        The connection notice is recorded only once the post went out, so one
        that failed leaves it owed and the channel is still told, by the plain
        notice. No session is held open across the post."""
        try:
            async with tenant_session(
                self._session_factory, self._bridge_tenant_id
            ) as session:
                told = await self._channel_connection_notice_store.get(
                    session, self._bridge_id, channel_id
                )
            await self._post_no_agents_notice(
                room_id, channel_id, added_by, announcing_connection=told is None
            )
            if told is None:
                async with tenant_session(
                    self._session_factory, self._bridge_tenant_id
                ) as session:
                    await self._channel_connection_notice_store.claim(
                        session, self._bridge_id, channel_id
                    )
                    await session.commit()
        except Exception:
            logger.exception(
                "Could not post the first notice in channel %s; telling it only "
                "that it is connected",
                channel_id,
            )
            try:
                await self.announce_connection(channel_id)
            except Exception:
                logger.warning(
                    "Channel %s could not be told it is connected to Switch; the "
                    "bridge tells it when it next starts",
                    channel_id,
                    exc_info=True,
                )

    async def _post_no_agents_notice(
        self,
        room_id: str,
        channel_id: str,
        added_by: str | None,
        *,
        announcing_connection: bool = False,
    ) -> None:
        """The agentless room's welcome, with an Invite button for each agent
        it suggests (`suggested_invites`). `added_by` is the platform account
        that brought Switch in, None when the platform did not say.

        Posted in the room, as every notice with buttons is, so a press on one
        of them finds the notice and its offers; the bridge relays it out."""
        text = _no_agents_notice(
            self._adapter.slash_invite_hint(channel_id),
            self._adapter.replies_and_commands_hint()
            if await self._adapter.sees_only_replies_and_commands(channel_id)
            else None,
            announcing_connection=announcing_connection,
        )
        offers = await self._suggested_invites(room_id, added_by)
        room_ids = self._channel_to_room.get(channel_id)
        tenant_id = await self._room_tenant(room_id)
        admin = self._admin_actor(tenant_id)
        if room_ids is None or admin is None:
            logger.error(
                "Posting the no-agents notice straight to channel %s, without its "
                "Invite buttons: %s",
                channel_id,
                "the channel maps to no room"
                if room_ids is None
                else f"no admin client is running for tenant {tenant_id}",
            )
            await self._adapter.admin_message(
                channel_id, text, message_type=AdminMessageType.NO_AGENTS
            )
            return
        with tenant_scope(tenant_id):
            await admin.send_admin(
                room_ids[1],
                text,
                message_type=AdminMessageType.NO_AGENTS,
                thread_root_id=None,
                extra_content=invite_offers_content(offers) if offers else None,
            )

    def _admin_actor(self, tenant_id: str) -> SystemActor | None:
        """The workspace's system client, which posts Switch's own notices in
        its rooms; None when none is running in this process."""
        return next(
            (
                client
                for client in self._client_lifecycle.get_by_type("admin", tenant_id)
                if isinstance(client, SystemActor)
            ),
            None,
        )

    async def _suggested_invites(
        self, room_id: str, added_by: str | None
    ) -> list[InviteOffer]:
        """`suggested_invites` for the platform account `added_by`, as the
        invite rule will judge it when it presses: by its `ExternalUser` row
        and everyone who linked it. An account Switch has not seen yet is
        nobody known."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            account = (
                await self._external_user_store.get_by_external_id(
                    session, self._bridge_id, added_by
                )
                if added_by is not None
                else None
            )
            claimants = (
                await self._external_user_store.claimant_ids(session, account.id)
                if account is not None
                else []
            )
            return await suggested_invites(
                session,
                tenant_id=self._bridge_tenant_id,
                room_id=room_id,
                sender_id=account.id if account is not None else None,
                claimant_ids=claimants,
            )

    def _no_agents_notice_soon(
        self, room_id: str, channel_id: str, added_by: str | None
    ) -> None:
        """Post the no-agents notice after a grace, unless an agent came.

        Kept with the member syncs so `stop` cancels it the same way."""
        task = asyncio.create_task(
            self._run_no_agents_notice(room_id, channel_id, added_by)
        )
        self._member_sync_tasks.add(task)
        task.add_done_callback(self._member_sync_tasks.discard)

    async def _run_no_agents_notice(
        self, room_id: str, channel_id: str, added_by: str | None
    ) -> None:
        with no_tenant(), self.log_scope(channel_id):
            try:
                await asyncio.sleep(NO_AGENTS_NOTICE_GRACE_SECONDS)
                async with tenant_session(
                    self._session_factory, self._bridge_tenant_id
                ) as session:
                    if await self._room_store.get_agent_ids(session, room_id):
                        return
                await self._post_no_agents_notice(room_id, channel_id, added_by)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Could not post the no-agents notice in channel %s", channel_id
                )

    async def _resolve_agents_for_channel(
        self, channel_id: str, channel_type: ChannelType
    ) -> list[str]:
        agent_names = await self._adapter.get_channel_agent_names(channel_id)

        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            if agent_names:
                agents = await self._agent_store.get_all(session)
                agent_by_name = {a.name: a.id for a in agents}
                return [agent_by_name[n] for n in agent_names if n in agent_by_name]

            agents = await self._agent_store.get_all(session)
            if channel_type == "lobby":
                return [a.id for a in agents]
            return []

    async def resolve_external_user_id_map(
        self, user_names: list[str]
    ) -> dict[str, str]:
        """Map each requested username to its external user id on this bridge.

        Only resolvable names appear in the returned dict; names with no
        matching external user on this bridge are omitted (and logged), so the
        caller can diff against the input to learn which ones failed.

        When the DB lookup misses, falls back to an exact match in the
        platform directory, so a person who has never messaged through Switch
        still resolves. A hit is persisted (an ``ExternalUser`` row and its
        human actor), so room membership, addressing and export all see the same
        person this resolution found.
        """
        async with self._session_factory() as session:
            users = await self._external_user_store.get_by_bridge(
                session, self._bridge_id
            )
        name_to_ext_id = {u.external_username: u.external_user_id for u in users}
        resolved: dict[str, str] = {}
        for name in user_names:
            ext_id = name_to_ext_id.get(name)
            if ext_id:
                resolved[name] = ext_id
            else:
                # Exact match on username or email only: a fuzzy directory
                # hit is a real person, and being wrong invites a stranger
                # into a private channel.
                try:
                    results = await self.adapter.search_directory_users(name)
                    match = next(
                        (
                            r
                            for r in results
                            if r.username == name
                            or (r.email is not None and r.email.lower() == name.lower())
                        ),
                        None,
                    )
                    if match:
                        ext = await self.ensure_external_user(
                            external_user_id=match.external_user_id,
                            external_username=match.username,
                        )
                        resolved[name] = ext.external_user_id
                        continue
                except (NotImplementedError, RuntimeError):
                    pass
                logger.warning(
                    "No external user found for username '%s' on bridge %s",
                    name,
                    self._bridge_id,
                )
        return resolved

    async def resolve_external_user_ids(self, user_names: list[str]) -> list[str]:
        resolved = await self.resolve_external_user_id_map(user_names)
        return list(resolved.values())

    async def ensure_users_in_room(
        self,
        room_id: str,
        transport_room_id: str,
        user_names: list[str],
    ) -> None:
        """For each resolvable name in `user_names`, ensure a running human actor
        client exists and is joined to the room.

        Resolution goes through `resolve_external_user_id_map`, the same
        answer the channel-invite path uses, so a person the platform
        directory can find is added here too. Unresolvable names are skipped
        (the resolver logs them); the on_user_joined callback or the inbound
        message path picks them up later."""
        resolved = await self.resolve_external_user_id_map(user_names)
        await self.ensure_external_users_in_room(
            room_id, transport_room_id, list(resolved.values())
        )

    async def ensure_external_users_in_room(
        self,
        room_id: str,
        transport_room_id: str,
        external_user_ids: list[str],
    ) -> None:
        """`ensure_users_in_room` for accounts already known by id, as for a
        linked identity: no name is resolved, since two accounts can share one."""
        for ext_id in external_user_ids:
            async with self._session_factory() as session:
                ext_user = await self._external_user_store.get_by_external_id(
                    session, self._bridge_id, ext_id
                )
            if ext_user is None:
                logger.error(
                    "External user %s resolved on bridge %s but has no record",
                    ext_id,
                    self._bridge_id,
                )
                continue
            await self._ensure_human_in_room(
                external_user_id=ext_user.external_user_id,
                external_username=ext_user.external_username,
                room_id=room_id,
                transport_room_id=transport_room_id,
            )

    async def _ensure_human_in_room(
        self,
        *,
        external_user_id: str,
        external_username: str,
        room_id: str,
        transport_room_id: str,
        quiet: bool = False,
    ) -> Actor[ClientConfig] | None:
        """Get-or-create the human actor for this external user and ensure it has
        actually joined the room. Returns the running human actor, or None if it
        couldn't be brought up or didn't join in time. Idempotent. `quiet`
        writes the arrival to history without waking any agent for it."""
        client_id = self._human_actors.get(external_user_id)
        if client_id is None:
            client_id = await self._create_human_actor(
                external_user_id, external_username
            )
        human_actor = self._client_lifecycle.get(client_id)
        if human_actor is None:
            if not external_username:
                if await self._human_actor_dropped(external_user_id, client_id):
                    return None
            elif await self._human_actor_replaced(
                external_user_id, external_username, client_id
            ):
                return await self._ensure_human_in_room(
                    external_user_id=external_user_id,
                    external_username=external_username,
                    room_id=room_id,
                    transport_room_id=transport_room_id,
                    quiet=quiet,
                )
            logger.error(
                "Human actor %s not running for external user %s",
                client_id,
                external_user_id,
            )
            return None
        await human_actor.wait_ready()
        try:
            if quiet:
                await self._room_service.ensure_client_in_room(
                    room_id, client_id, quiet=True
                )
            else:
                await self._room_service.ensure_client_in_room(room_id, client_id)
        except Exception:
            if not external_username:
                if await self._human_actor_dropped(external_user_id, client_id):
                    return None
            elif await self._human_actor_replaced(
                external_user_id, external_username, client_id
            ):
                return await self._ensure_human_in_room(
                    external_user_id=external_user_id,
                    external_username=external_username,
                    room_id=room_id,
                    transport_room_id=transport_room_id,
                    quiet=quiet,
                )
            logger.exception(
                "Failed to add human actor %s to room %s", client_id, room_id
            )
            return None

        # A human actor runs no consumer, so nothing of its own accepts the
        # invitation: provisioning records the membership itself. A message
        # written before that row lands predates the join and is filtered by
        # the room's readers, so the message that triggered the provisioning
        # would be lost. Block until the membership is observed.
        if not await human_actor.wait_joined(transport_room_id, HUMAN_JOIN_TIMEOUT):
            logger.error(
                "Human actor %s (external user %s) did not join room %s within %ss — "
                "cannot relay its message",
                human_actor.transport_user_id,
                external_user_id,
                transport_room_id,
                HUMAN_JOIN_TIMEOUT,
            )
            return None
        return human_actor

    async def _handle_inbound_interaction(
        self, interaction: InboundInteraction
    ) -> None:
        """Someone operated a control on a message this bridge posted."""
        if interaction.action_id == INTERRUPT_ACTION:
            await self._handle_stop_press(interaction)
            return
        if interaction.action_id == ANSWER_ACTION:
            await self._press_secret_answer(interaction)
            return
        if (
            is_prompt_token(interaction.value)
            or prompt_offer_in(interaction.value) is not None
        ):
            await answer_prompt(
                interaction,
                adapter=self._adapter,
                session_factory=self._session_factory,
                tenant_id=self._bridge_tenant_id,
                external_user_store=self._external_user_store,
                user_store=self._user_store,
                bridge_id=self._bridge_id,
                telemetry=getattr(self, "_telemetry", None),
            )
            return
        if interaction.action_id.startswith(UI_ACTION_PREFIX):
            await self._handle_card_press(interaction)
            return
        if self._approval_answers is None:
            return
        answered = await self._approval_answers.for_press(interaction)
        if isinstance(answered, Refused):
            await self._tell_refused(
                interaction, answered, thread_ref=interaction.thread_ref
            )

    async def _handle_stop_press(self, interaction: InboundInteraction) -> None:
        """Someone pressed Stop on the message showing a turn.

        Two things are taken from the press: which message it was on, and who
        the platform says pressed it. The session and room come from the turn
        behind that message; the turn to stop is the one the control named
        when it was drawn, and a press naming a turn that is no longer running
        is refused rather than stopping whatever runs now. The press is then
        judged like the room's own `!interrupt`, by the agent's addressing
        policy, and relayed to the session over its agent's stream.
        """
        publisher = self._activity_publisher
        if publisher is None or interaction.message_ref is None:
            return

        async def tell(text: str) -> None:
            await self._adapter.tell_actor(
                interaction.channel_id,
                interaction.sender_id,
                interaction.sender_name,
                interaction.thread_ref,
                text,
            )

        target = await publisher.stop_target(
            interaction.channel_id, interaction.message_ref
        )
        if target is None:
            logger.warning(
                "Ignoring a stop press in %s on bridge %s: message %s shows no "
                "turn this bridge can still reach.",
                interaction.channel_id,
                self._bridge_id,
                interaction.message_ref,
            )
            await tell("There's nothing running here to stop any more.")
            return
        actor_id = await self._identify_actor(interaction)
        if actor_id is None:
            logger.warning(
                "Ignoring a stop press on session %s: no Switch identity for %s "
                "on bridge %s.",
                target.session_id,
                interaction.sender_id,
                self._bridge_id,
            )
            await tell(
                "Switch couldn't match your account to this channel, so the "
                "agent was not stopped."
            )
            return
        if (
            target.running_turn_id is None
            or target.running_turn_id != interaction.value
        ):
            await tell(
                "The agent had already finished that work, so nothing was stopped."
            )
            return
        try:
            await self._session_activity_service.authorize_room_control(
                target.agent_id,
                target.room_id,
                PlatformPerson(actor_id),
                doing="stop it",
            )
        except SessionError as error:
            logger.warning(
                "Refused a stop press on session %s by %s (%s): %s",
                target.session_id,
                actor_id,
                error.code,
                error,
            )
            if error.code == "NOT_AUTHORIZED":
                await tell(
                    "You can't stop this agent: only people allowed to give it "
                    "instructions in this room can."
                )
            else:
                await tell("Switch couldn't stop the agent.")
            return
        frame = stop_control_frame(
            agent_id=target.agent_id,
            session_id=target.session_id,
            room_id=target.room_id,
            actor_id=actor_id,
            message_ref=interaction.message_ref,
            turn_id=interaction.value,
            thread_id=target.thread_id,
            surface=self._bridge_type,
        )
        if not self._connections.relay_session_command(target.agent_id, frame):
            logger.warning(
                "Could not relay a stop press to session %s: agent %s has no "
                "connection that carries session commands.",
                target.session_id,
                target.agent_id,
            )
            await tell(
                "The agent isn't connected to Switch right now, so it couldn't "
                "be told to stop."
            )
            return
        emit_safely_as(
            getattr(self, "_telemetry", None),
            "session_control",
            Attribution(
                source="messaging_app",
                person=await self._linked_person(interaction.sender_id),
                chat_account=self._counted_chat_account(interaction.sender_id),
            ),
            {"action": "interrupt", "via": "room", "all_agents": False},
        )
        await tell(
            "Switch has asked the agent to stop its current work. The activity "
            "message will say when it has."
        )

    async def _handle_card_press(self, interaction: InboundInteraction) -> None:
        """Someone pressed a button on an agent's card (`ui_spec`).

        Only which message it was on and who the platform says pressed it are
        taken from the press. The room, the agent and the thread come from the
        room message the bridge posted as that message, and the button has to
        be one that message's card drew. The press then goes to the room as the
        presser's message to the agent, in the card's thread, through the path
        a typed message takes, so it gets the same identity and Switch Trust
        checks, once the presser is shown to be someone who may address the
        author (the check a stop press takes). It addresses the card's author and no one else: what the
        button says is made inert, and goes structured under `UI_PRESS_KEY`
        unless Switch Trust changed or flagged it.
        A card takes one answer, recorded on the bridge's mapping of the
        card's post before the press is delivered; any later press is refused.
        """

        async def tell(text: str) -> None:
            await self._adapter.tell_actor(
                interaction.channel_id,
                interaction.sender_id,
                interaction.sender_name,
                interaction.thread_ref,
                text,
            )

        room_ids = self._channel_to_room.get(interaction.channel_id)
        card_ref = interaction.message_ref
        card_event_id = (
            await self._event_for_external_post(card_ref)
            if card_ref is not None
            else None
        )
        if room_ids is None or card_ref is None or card_event_id is None:
            logger.warning(
                "Ignoring a card press in %s on bridge %s: message %s maps to no "
                "room message",
                interaction.channel_id,
                self._bridge_id,
                interaction.message_ref,
            )
            await tell(
                "This card is no longer connected to a Switch room, so your "
                "answer was not sent."
            )
            return
        room_id, transport_room_id = room_ids
        try:
            human_actor = await self._ensure_human_in_room(
                external_user_id=interaction.sender_id,
                external_username=interaction.sender_name,
                room_id=room_id,
                transport_room_id=transport_room_id,
            )
        except BridgeLimitReached as reached:
            logger.warning(
                "Ignoring a card press on %s by %s: %s",
                card_event_id,
                interaction.sender_id,
                reached,
            )
            await tell(f"🚫 Your press was not taken. {reached}")
            return
        if human_actor is None or human_actor.transport is None:
            logger.warning(
                "Ignoring a card press on %s: no Switch identity for %s on bridge %s",
                card_event_id,
                interaction.sender_id,
                self._bridge_id,
            )
            await tell(
                "Switch couldn't identify your account, so your answer was not sent."
            )
            return
        card = await human_actor.transport.get_event(transport_room_id, card_event_id)
        if (
            card is not None
            and ADMIN_MARKER in card.content
            and AGENT_CHANGE_KEY in card.content
        ):
            await self._press_agent_change(interaction, card, card_event_id, tell)
            return
        if (
            card is not None
            and ADMIN_MARKER in card.content
            and INVITE_OFFERS_KEY in card.content
        ):
            await self._press_invite(
                interaction,
                card,
                card_event_id,
                (room_id, transport_room_id),
                human_actor.transport_user_id,
                tell,
            )
            return
        spec: UISpec | None = None
        button: ButtonProps | None = None
        author: Agent | None = None
        if card is not None and card.sender_name:
            try:
                spec = parse_ui_spec(card.content.get(UI_CONTENT_KEY))
            except UISpecError:
                spec = None
            if spec is not None:
                async with self._session_factory() as session:
                    author = await self._agent_store.get_by_name(
                        session, card.sender_name
                    )
            if spec is not None and author is not None:
                button = pressed_button(spec, interaction.action_id, interaction.value)
        if card is None or spec is None or author is None or button is None:
            logger.warning(
                "Ignoring a card press on %s: %s/%s is not a button an agent's "
                "card drew there",
                card_event_id,
                interaction.action_id,
                interaction.value,
            )
            await tell(
                "That button isn't on an agent's card in this room, so your "
                "answer was not sent."
            )
            return
        agent_name = _inert(author.display_name or author.name)
        try:
            await self._session_activity_service.authorize_room_control(
                author.id,
                room_id,
                PlatformPerson(human_actor.transport_user_id),
                doing="answer its card",
            )
        except SessionError as error:
            logger.warning(
                "Refused a card press on %s from %s: %s",
                card_event_id,
                interaction.sender_id,
                error,
            )
            await tell(
                f"You can't answer this card: you're not allowed to address {agent_name}."
                if error.code == "NOT_AUTHORIZED"
                else f"You can't answer this card: {agent_name} is not available."
            )
            return
        channel_type = await self._adapter.get_channel_type(interaction.channel_id)
        root_id = await self._external_post_for_event(
            card.thread_root_event_id or card_event_id
        )
        async with self._session_factory() as session:
            answered = await self._bridge_message_map_store.answer_card(
                session,
                bridge_id=self._bridge_id,
                external_post_id=card_ref,
                answer={
                    "by": answerer_name(interaction.sender_display_name),
                    # Who `by` names, which the name alone cannot say:
                    # erasing them finds their answers by it.
                    CARD_ANSWERER_ID: human_actor.transport_user_id,
                    "label": button.label,
                },
            )
            await session.commit()
        if answered is not None:
            await tell(
                f"This card was already answered by {_inert(str(answered['by']))} "
                f"({_inert(str(answered['label']))})."
            )
            return
        details = f"action: {button.id}" + (
            f", value: {button.value}" if button.value else ""
        )

        async def release() -> None:
            async with self._session_factory() as session:
                await self._bridge_message_map_store.clear_card_answer(
                    session, bridge_id=self._bridge_id, external_post_id=card_ref
                )
                await session.commit()

        # A failure before the send releases the claim; once the send may have
        # happened the card stays answered, however the relay ends.
        sending: list[bool] = []
        held = _PRESS_SENDING.set(sending)
        try:
            delivered = await self._handle_inbound_message(
                InboundMessage(
                    channel_id=interaction.channel_id,
                    channel_type=channel_type,
                    sender_id=interaction.sender_id,
                    sender_name=interaction.sender_name,
                    content=(
                        f"@{card.sender_name} Clicked “{_inert(button.label)}” "
                        f"({_inert(details)})"
                    ),
                    # Its own post, never the card's, and the same on a retry so the
                    # room writes it once (`_post_source`).
                    message_ref=(
                        f"{card_event_id}#press:{button.id}:{interaction.sender_id}"
                    ),
                    root_id=root_id,
                    extra_content={
                        UI_PRESS_KEY: {
                            "action": button.id,
                            "value": button.value,
                            "label": button.label,
                            "card_event_id": card_event_id,
                        }
                    },
                )
            )
        except (Exception, asyncio.CancelledError):
            if not sending:
                await asyncio.shield(release())
            raise
        finally:
            _PRESS_SENDING.reset(held)
        if delivered is None:
            await release()
            await tell(f"Your answer could not be delivered to {agent_name}.")
            return
        await self._adapter.settle_card_press(
            interaction.model_copy(
                update={
                    "sender_display_name": answerer_name(
                        interaction.sender_display_name
                    )
                }
            ),
            button.label,
            author=card.sender_name,
            spec=spec,
            body=card.content["body"],
        )

    async def _claimants(self, session: AsyncSession, sender_id: str) -> list[str]:
        """The Switch users who linked the platform account `sender_id`."""
        account = await self._external_user_store.get_by_external_id(
            session, self._bridge_id, sender_id
        )
        if account is None:
            return []
        return await self._external_user_store.claimant_ids(session, account.id)

    async def _press_secret_answer(self, interaction: InboundInteraction) -> None:
        """Answer pressed on the notice that an agent asked its owner for a
        secret (`agent_secrets/forms.py`): the owner gets the form, anyone else
        is told privately who can answer. The request is the press's value,
        looked up afresh, so a press on a notice whose request was answered
        or lapsed opens nothing. Done inside the platform's few seconds for
        opening a form, so it reads only the database."""

        async def tell(text: str) -> None:
            await self._adapter.tell_actor(
                interaction.channel_id,
                interaction.sender_id,
                interaction.sender_name,
                interaction.thread_ref,
                text,
            )

        if not agent_secrets_enabled(self._adapter.feature_flags):
            await tell(SECRETS_OFF)
            return
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            found = await waiting_request(session, interaction.value)
            if found is None:
                await tell(GONE)
                return
            request, agent = found
            claimants = await self._claimants(session, interaction.sender_id)
            owner = await session.get(User, request.owner_id)
            if owner is None:
                await tell(GONE)
                return
            if owner.id not in claimants:
                await tell(
                    f"Only {owner.name} can answer this."
                    + ("" if claimants else f" {LINK_YOUR_ACCOUNT}")
                )
                return
            if await owner_is_suspended(session, owner.id):
                await tell(ACCOUNT_SUSPENDED_MESSAGE)
                return
            try:
                await deliverable_machine(session, agent, owner)
            except HTTPException as error:
                await tell(f"You can't give it here: {error.detail}")
                return
        await self._adapter.open_secret_form(
            interaction,
            SecretForm(
                request_id=request.request_id,
                agent_name=agent.display_name or agent.name,
                name=request.name,
                purpose=request.purpose,
            ),
        )

    async def _handle_secret_answer(self, answer: InboundSecretAnswer) -> None:
        """A submitted secret form: given as the request asked, and the
        submitter told how it went, privately. The value is in hand only
        here; a failure is logged by its type and place alone, never its
        message, which could quote it."""
        try:
            text = await self._give_secret_answer(answer)
        except Exception as error:
            logger.error(
                "Could not answer secret request %s from %s on bridge %s: %s",
                answer.request_id,
                answer.sender_id,
                self._bridge_id,
                failure_without_message(error),
            )
            text = (
                "Switch couldn't give the secret, so nothing was kept. Try again, "
                "or give it in Switch Console."
            )
        await self._adapter.tell_actor(
            answer.channel_id,
            answer.sender_id,
            answer.sender_name,
            answer.thread_ref,
            text,
        )

    async def _give_secret_answer(self, answer: InboundSecretAnswer) -> str:
        """What to tell the submitter, having given the secret or not. The
        press's checks are made again: the form's fields are the platform's
        word for what was submitted, not that the submitter may."""
        if not agent_secrets_enabled(self._adapter.feature_flags):
            return f"{SECRETS_OFF} Nothing was kept."
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            found = await waiting_request(session, answer.request_id)
            if found is None:
                return f"{GONE} Nothing was kept."
            request, agent = found
            owner = await session.get(User, request.owner_id)
            claimants = await self._claimants(session, answer.sender_id)
            if owner is None or owner.id not in claimants:
                return "Only the agent's owner can answer this. Nothing was kept."
            if await owner_is_suspended(session, owner.id):
                return ACCOUNT_SUSPENDED_MESSAGE
            value = answer.value.get_secret_value()
            try:
                told = await answer_from_value(
                    session,
                    self._client_lifecycle,
                    request=request,
                    owner=owner,
                    agent=agent,
                    value=value,
                )
            except HTTPException as error:
                return f"The secret was not given: {error.detail}"
        label = agent.display_name or agent.name
        as_delivery = DELIVERIES[infer_delivery(value)]
        if not told:
            return (
                f"Saved {request.name} for {label} as {as_delivery}, but the agent "
                "could not be told; it will see it in list_my_secrets."
            )
        return (
            f"Gave {request.name} to {label} as {as_delivery}. Its next session "
            "gets it."
        )

    async def _press_invite(
        self,
        interaction: InboundInteraction,
        card: Message,
        card_event_id: str,
        room_ids: tuple[str, str],
        presser: str,
        tell: Callable[[str], Awaitable[None]],
    ) -> None:
        """Invite pressed on one of Switch's notices (`invite_offers`): run as
        the presser (`presser`, who they post as here) typing `!invite-agent`
        for the agent the button's offer names.

        The agent comes from the notice's own offers, never the press, and
        the rule that decides is the one the command takes
        (`chat_invite_refusal`). A room that takes no posts (frozen or
        archived), or a buddy chat (`_is_buddy_chat`), refuses it as it
        refuses the command. A refusal is told to
        the presser alone and changes nothing. Once the agent is in, the room
        is told who added it, the notice is drawn again from who is in the
        room (`_redraw_invite_notice`), and when the offer names the message
        that tagged the agent, the agent is handed that message
        (`Provisioning.hand_over`), whether this press or something else put
        it in the room. `room_ids` are the notice's room and its transport
        id."""
        room_id, transport_room_id = room_ids
        offer = pressed_offer(
            invite_offers_in(card.content), interaction.action_id, interaction.value
        )
        if offer is None:
            logger.warning(
                "Ignoring a press on invite notice %s: %s/%s is not one of its buttons",
                card_event_id,
                interaction.action_id,
                interaction.value,
            )
            await tell("That button isn't on this notice, so no agent was invited.")
            return
        refusal: str | None = None
        async with self._session_factory() as session:
            room = await self._room_store.get(session, room_id)
            target = await self._agent_store.get(session, offer.agent_id)
            in_room = target is not None and target.id in (
                await self._room_store.get_agent_ids(session, room_id)
            )
            state = read_only_state(room) if room is not None else None
            if target is not None and not in_room and state is None:
                refusal = await chat_invite_refusal(
                    self._invite_resolver(),
                    session,
                    target=target,
                    room_id=room_id,
                    sender=presser,
                    markdown=False,
                )
        if state is not None:
            logger.info(
                "Refused an invite press in room %s by %s: the room is %s",
                room_id,
                interaction.sender_id,
                state,
            )
            await tell(_invite_read_only_notice(state))
            return
        if target is None:
            await tell("That agent no longer exists, so it wasn't invited.")
            return
        label = target.display_name or target.name
        if not in_room:
            if await self._is_buddy_chat(interaction.channel_id):
                logger.info(
                    "Refused an invite press for %s in buddy chat %s by %s",
                    target.name,
                    interaction.channel_id,
                    interaction.sender_id,
                )
                await tell(BUDDY_CHAT_REFUSAL)
                return
            if refusal is not None:
                logger.info(
                    "Refused an invite press for %s in room %s by %s",
                    target.name,
                    room_id,
                    interaction.sender_id,
                )
                await tell(refusal)
                return
            inviter = _inert(answerer_name(interaction.sender_display_name))
            added_label = agent_label_with_identifier(target.display_name, target.name)

            async def say_added() -> None:
                await self._tell_room_changed(
                    room_id,
                    transport_room_id,
                    f"{inviter} added **{added_label}** to this room.",
                    card.thread_root_event_id or card_event_id,
                )

            try:
                added = await self._room_service.add_agents_to_room(
                    room_id, agent_names=[target.name], once_recorded=say_added
                )
            except RoomAgentsFull as full:
                await tell(f"🚫 {label} can't join this room: {full}")
                return
            in_room = not added
        if in_room:
            await tell(f"{label} is already in this room.")
        await self._redraw_invite_notice(interaction.channel_id, card_event_id)
        if offer.message_id is None:
            return
        try:
            await self._provisioning.hand_over(
                await self._room_tenant(room_id), room_id, offer.message_id, target.id
            )
        except Exception:
            logger.error(
                "Agent %s is in room %s but could not be handed message %s",
                target.name,
                room_id,
                offer.message_id,
                exc_info=True,
            )
            await tell(
                f"{label} is in the room, but Switch couldn't pass it the message "
                "that tagged it. Mention it again to ask it."
            )

    async def _tell_room_changed(
        self, room_id: str, transport_room_id: str, body: str, thread_root_id: str
    ) -> None:
        """Say in the room, as Switch, that it changed: what a room command
        answers once it changed the room. Logged when it cannot be said."""
        tenant_id = await self._room_tenant(room_id)
        admin = self._admin_actor(tenant_id)
        if admin is None:
            logger.error(
                "Room %s was not told, as no admin client is running for tenant %s: %s",
                room_id,
                tenant_id,
                body,
            )
            return
        with tenant_scope(tenant_id):
            await admin.send_admin(
                transport_room_id,
                body,
                message_type=AdminMessageType.ROOM_CHANGE,
                thread_root_id=thread_root_id,
            )

    async def _redraw_invite_notice(self, channel_id: str, notice_id: str) -> None:
        """Draw the invite notice `notice_id` again from who is in its room
        now: an Invite button for each offered agent still out, and a line for
        each one in (`invite_card`, `invite_notice_text`).

        What it shows is read from the room, not from what any process drew,
        so it can be drawn from whichever process took the press. Two presses
        drawing at once could each draw what they read; so after drawing, the
        room is read again, and the notice drawn again until what it shows is
        what the room holds."""
        drawn: frozenset[str] | None = None
        for _ in range(_INVITE_REDRAWS):
            async with self._session_factory() as session:
                notice = await self._message_store.get_by_transport_event_id(
                    session, notice_id
                )
                agent_ids = (
                    set(await self._room_store.get_agent_ids(session, notice.room_id))
                    if notice is not None
                    else set()
                )
            offers = invite_offers_in(notice.content) if notice is not None else []
            if notice is None or not offers:
                logger.warning(
                    "Not drawing invite notice %s in %s again: it is gone or offers "
                    "nothing",
                    notice_id,
                    channel_id,
                )
                return
            in_room = frozenset(
                offer.agent_id for offer in offers if offer.agent_id in agent_ids
            )
            if in_room == drawn:
                return
            ref = await self._external_post_for_event(notice_id)
            if ref is None:
                logger.warning(
                    "Invite notice %s has no post in %s, so it stays as it was",
                    notice_id,
                    channel_id,
                )
                return
            await self._adapter.update_admin_card(
                channel_id,
                ref,
                invite_notice_text(notice.body or "", offers, in_room),
                invite_card(offers, in_room),
                None,
            )
            drawn = in_room
        logger.warning(
            "Invite notice %s in %s was still changing after %d redraws; it shows "
            "the room as it was at the last",
            notice_id,
            channel_id,
            _INVITE_REDRAWS,
        )

    async def _press_agent_change(
        self,
        interaction: InboundInteraction,
        card: Message,
        card_event_id: str,
        tell: Callable[[str], Awaitable[None]],
    ) -> None:
        """Approve, Drop or Ask again pressed on the notice asking an owner to
        confirm a change: run as `!agent-change <agent> confirm|drop|again
        <nonce>` typed by the presser under the notice, so it is checked,
        answered and used up exactly as the typed command is. The agent and
        nonce come from the notice, never the press, and only its own
        buttons count, whichever state it shows. The card is not claimed, so
        a refused press leaves the buttons for the owner.

        Someone who plainly is not the owner is told so privately and nothing
        is posted in the room; the command, which checks again, remains the
        authority."""
        change = card.content.get(AGENT_CHANGE_KEY)
        fields = (
            tuple(change.get(key) for key in ("agent", "nonce", "owner_id", "owner"))
            if isinstance(change, dict)
            else ()
        )
        button = None
        if (
            len(fields) == 4
            and all(isinstance(value, str) and value for value in fields)
            and not interaction.action_id.startswith(UI_POSITION_PREFIX)
        ):
            nonce = str(fields[1])
            button = next(
                (
                    pressed
                    for drawn in (notice_card(nonce), again_card(nonce))
                    if (
                        pressed := pressed_button(
                            parse_ui_spec(drawn),
                            interaction.action_id,
                            interaction.value,
                        )
                    )
                    is not None
                ),
                None,
            )
        if button is None:
            logger.warning(
                "Ignoring a press on agent change notice %s: %s/%s is not one "
                "of its buttons",
                card_event_id,
                interaction.action_id,
                interaction.value,
            )
            await tell("That button isn't on this notice, so nothing was changed.")
            return
        agent, nonce, owner_id, owner = (str(value) for value in fields)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            account = await self._external_user_store.get_by_external_id(
                session, self._bridge_id, interaction.sender_id
            )
            claimants = (
                await self._external_user_store.claimant_ids(session, account.id)
                if account is not None
                else []
            )
        if owner_id not in claimants:
            doing = "reopen" if button.id == "again" else "approve"
            await tell(
                f"Only {owner} can {doing} this."
                + ("" if claimants else f" {LINK_YOUR_ACCOUNT}")
            )
            return
        await self._handle_inbound_command(
            InboundCommand(
                channel_id=interaction.channel_id,
                channel_type=await self._adapter.get_channel_type(
                    interaction.channel_id
                ),
                sender_id=interaction.sender_id,
                sender_name=interaction.sender_name,
                command=CONFIRM_COMMAND,
                args=f"{agent} {button.id} {nonce}",
                # Its own post: the platform delivering this press again runs
                # it once, while pressing again (after linking an account,
                # say) is a new post.
                message_ref=(
                    f"{card_event_id}#press:{button.id}:{interaction.sender_id}"
                    + (
                        f":{interaction.interaction_id}"
                        if interaction.interaction_id
                        else ""
                    )
                ),
                root_id=await self._external_post_for_event(
                    card.thread_root_event_id or card_event_id
                ),
            )
        )

    async def _handle_text_answer(self, msg: InboundMessage) -> bool:
        """An answer to an approval card, typed rather than pressed, and
        whether the message was one, taken or refused.

        Runs alongside the relay rather than instead of it: an answer is also
        something the person said in the channel, and the room sees it either
        way.
        """
        if self._approval_answers is None:
            return False
        answered = await self._approval_answers.for_text(msg)
        if isinstance(answered, Refused):
            await self._tell_refused(msg, answered, thread_ref=answered.card_ref)
        elif answered is None:
            await self._tell_if_waiting(msg)
        return answered is not None

    async def _tell_if_waiting(self, msg: InboundMessage) -> None:
        """Tell the sender, once, that an open card is holding the agent up.

        A courtesy, so it never stands between the message and the room: a
        failure here is logged and the relay carries on.
        """
        assert self._approval_answers is not None
        try:
            waiting = await self._approval_answers.waiting_notice(msg)
            if waiting is not None:
                await self._adapter.tell_actor(
                    msg.channel_id,
                    msg.sender_id,
                    msg.sender_name,
                    waiting.card_ref,
                    waiting.text,
                )
        except Exception:
            logger.exception(
                "Could not tell %s in %s that a card is waiting",
                msg.sender_name,
                msg.channel_id,
            )

    async def _tell_refused(
        self, actor: InboundActor, refused: Refused, thread_ref: str | None
    ) -> None:
        """Tell whoever answered that it did not land.

        The refusal is already in the log by the time this runs; this is the
        half of it the person can see. How privately depends on the platform,
        and a platform that cannot say it at all logs and returns, so this is
        best effort by design and never the thing that decides an answer.
        """
        await self._adapter.tell_actor(
            actor.channel_id,
            actor.sender_id,
            actor.sender_name,
            thread_ref,
            refused.told(),
        )

    async def _identify_actor(self, actor: InboundActor) -> str | None:
        """The Switch identity behind the platform account that acted.

        None where the channel maps to no room, or the human actor cannot be brought
        into it. Both are refusals: an answer carries who gave it, and there is
        no default actor to fall back on.
        """
        room_ids = self._channel_to_room.get(actor.channel_id)
        if room_ids is None:
            logger.warning(
                "Ignoring an answer in %s: the channel maps to no room",
                actor.channel_id,
            )
            return None
        room_id, transport_room_id = room_ids
        human_actor = await self._ensure_human_in_room(
            external_user_id=actor.sender_id,
            external_username=actor.sender_name,
            room_id=room_id,
            transport_room_id=transport_room_id,
        )
        return human_actor.transport_user_id if human_actor is not None else None

    async def _handle_user_joined_channel(self, join: InboundUserJoin) -> None:
        """Called by the adapter when an external user joins a bridged
        channel (e.g. someone adds louisa to a Mattermost channel via the
        Mattermost UI). Auto-creates the Switch room if the channel isn't
        mapped yet (same as the lazy inbound-message path), then ensures
        the human actor exists and is joined to the room."""
        if await self._is_registered_agent(join.external_username):
            # The account that joined is actually a bridged Switch agent (its
            # bot account), not an external user. Route it through the agent-join
            # path so it maps to a single agent participant instead of spawning a
            # duplicate "user" identity.
            await self._handle_agent_joined_channel(
                InboundAgentJoin(
                    channel_id=join.channel_id,
                    channel_type=join.channel_type,
                    agent_name=join.external_username,
                    adder_unknown=False,
                    channel_name=join.channel_name,
                )
            )
            return
        room_ids = self._channel_to_room.get(join.channel_id)
        if room_ids is None:
            lock = self._channel_locks.setdefault(join.channel_id, asyncio.Lock())
            async with lock:
                room_ids = self._channel_to_room.get(join.channel_id)
                if room_ids is None:
                    room_ids = await self._create_room_for_channel(
                        channel_id=join.channel_id,
                        channel_type=join.channel_type,
                        acting_sender_id=join.external_user_id,
                        sender_name=join.external_username,
                        channel_name=join.channel_name,
                    )
            if room_ids is None:
                return
        room_id, transport_room_id = room_ids
        await self._ensure_human_in_room(
            external_user_id=join.external_user_id,
            external_username=join.external_username,
            room_id=room_id,
            transport_room_id=transport_room_id,
            quiet=join.quiet,
        )

    #: How long a removal Switch asked for waits for the platform's report of
    #: it before the report is taken as someone leaving on their own.
    EXPECTED_REMOVAL_SECONDS = 120.0

    def expect_removals(
        self,
        channel_id: str,
        external_user_ids: Collection[str],
        removed_by: str | None,
    ) -> None:
        """Note that Switch is about to remove these people from the channel
        at `removed_by`'s request, so the leave the platform reports names
        them rather than reading as the person leaving."""
        now = time.monotonic()
        for external_user_id in external_user_ids:
            self._expected_removals[(channel_id, external_user_id)] = (removed_by, now)

    def forget_expected_removals(
        self, channel_id: str, external_user_ids: Collection[str]
    ) -> None:
        """Drop expectations for removals the platform refused."""
        for external_user_id in external_user_ids:
            self._expected_removals.pop((channel_id, external_user_id), None)

    def _expected_remover(
        self, channel_id: str, external_user_id: str
    ) -> tuple[bool, str | None]:
        """Whether Switch asked for this removal recently, and who asked."""
        cutoff = time.monotonic() - self.EXPECTED_REMOVAL_SECONDS
        for key, (_, at) in list(self._expected_removals.items()):
            if at < cutoff:
                del self._expected_removals[key]
        found = self._expected_removals.pop((channel_id, external_user_id), None)
        return (found is not None, found[0] if found else None)

    async def _handle_user_left_channel(self, leave: InboundUserLeave) -> None:
        """Called by the adapter when a person leaves a bridged channel or is
        taken out of it on the platform. They are taken out of the channel's
        room, which stops their delivery and ends what being in the room let
        them do.

        Someone Switch never put in the room, or a channel with no room, is
        nothing to undo. Nor is the platform asked to remove them: it just
        said they are gone.
        """
        room_ids = self._channel_to_room.get(leave.channel_id)
        if room_ids is None:
            return
        room_id, _ = room_ids
        if leave.external_user_id not in self._human_actors:
            return
        asked, remover = self._expected_remover(
            leave.channel_id, leave.external_user_id
        )
        await self._room_service.remove_people_from_room(
            room_id,
            [leave.external_user_id],
            removed_by=remover if asked else leave.removed_by_name,
            removed_by_kind="user" if asked else "platform",
        )

    # ── Human actor lifecycle ─────────────────────────────────────────────────────

    async def _repair_placeholder_username(
        self, external_user_id: str, resolved_username: str
    ) -> None:
        """Replace a stored name that is really a platform id, now we have one.

        Switch files someone under the name it first saw, and a platform that
        supplied none left its own id there — which then reads as that person's
        name in the room title, on their client and in every agent
        reply that addresses them. Repairing on the way past needs no migration
        for the rows already written.

        Runs on every inbound message on every bridge, so the common path — a
        stored name that is fine — must not cost a query. Once someone's stored
        name is known not to be a placeholder it cannot become one again (the
        repair below is one-way), so that answer is remembered and the lookup
        happens once per person rather than once per message.

        Deliberately one-way: an id is replaced by a name, never the reverse,
        and a name is never replaced by another name. Renaming someone people
        have been addressing for weeks because a platform changed its mind about
        their display name would be worse than the problem.
        """
        if not resolved_username or not external_user_id:
            return
        if external_user_id in self._names_known_good:
            return
        if self._adapter.is_placeholder_username(resolved_username):
            return
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            existing = await self._external_user_store.get_by_external_id(
                session, self._bridge_id, external_user_id
            )
            if existing is None:
                # Not filed yet; the caller creates them a moment later under
                # the name we already have, so there is nothing to repair and
                # nothing worth remembering.
                return
            if existing.external_username == resolved_username or not (
                self._adapter.is_placeholder_username(existing.external_username)
            ):
                self._names_known_good.add(external_user_id)
                return
            logger.info(
                "Renaming external user %s from its %s id to '%s'",
                external_user_id,
                self._bridge_type,
                resolved_username,
            )
            await self._external_user_store.rename(
                session, existing.id, resolved_username
            )
            await session.commit()
            client_id = existing.client_id
        # The client keeps its localpart, since that is an address and
        # changing it would orphan the history, but its display name is what
        # people read.
        human_actor = self._client_lifecycle.get(client_id)
        if human_actor is not None:
            try:
                await human_actor.set_display_name(resolved_username)
            except Exception:
                logger.warning(
                    "Renamed external user %s but could not update the display "
                    "name of its HumanActor",
                    external_user_id,
                    exc_info=True,
                )

    async def ensure_external_user(
        self, *, external_user_id: str, external_username: str
    ) -> ExternalUser:
        """Get-or-create the `ExternalUser` record for a platform identity,
        without waiting for that person to speak.

        The inbound path creates these lazily on first message, which leaves
        nobody to claim for a workspace that has only just been connected.
        Claiming an identity (CHOO-2137) needs the record to exist up front, so
        this provisions the same human actor the inbound path would have.
        """
        async with self._session_factory() as session:
            existing = await self._external_user_store.get_by_external_id(
                session, self._bridge_id, external_user_id
            )
        if existing is not None:
            return existing

        client_id = await self._create_human_actor(external_user_id, external_username)

        async with self._session_factory() as session:
            created = await self._external_user_store.get_by_client_id(
                session, client_id
            )
        if created is None:
            raise RuntimeError(
                f"Human actor for external user {external_user_id} on bridge "
                f"{self._bridge_id} was created without an ExternalUser record"
            )
        return created

    async def forget_human(self, external_user_id: str, transport_user_id: str) -> None:
        """Drop what this bridge remembers about a person whose identity was erased.

        Called once their rows are gone and their client is stopped. If they
        write again they are provisioned afresh, as someone never seen before.
        What the platform side keeps about them is forgotten too
        (`PlatformAdapter.forget_person`), last, so a failure there leaves
        nothing of them in memory.
        """
        lock = self._human_actor_locks.setdefault(external_user_id, asyncio.Lock())
        async with lock:
            self._human_actors.pop(external_user_id, None)
            self._names_known_good.discard(external_user_id)
            self._human_user_ids.discard(transport_user_id)
        await self._adapter.forget_person(external_user_id)

    async def _create_human_actor(
        self, external_user_id: str, external_username: str
    ) -> str:
        """Mint the client identity that stands in for a person on the platform.

        Bound to the **bridge's** tenant, not to whatever room the message
        that triggered it arrived in. A human actor is per-bridge and outlives that
        message: the same client is reused for every room this person speaks
        in, so a client row stamped with the first room's tenant would be
        wrong for the second — and the client task it starts must not carry
        that tenant either, which is why `ClientLifecycleService` unbinds
        before running one.
        """
        lock = self._human_actor_locks.setdefault(external_user_id, asyncio.Lock())
        async with lock:
            with tenant_scope(self._bridge_tenant_id):
                return await self._create_human_actor_locked(
                    external_user_id, external_username
                )

    async def _create_human_actor_locked(
        self, external_user_id: str, external_username: str
    ) -> str:
        existing = self._human_actors.get(external_user_id)
        if existing is not None:
            async with self._session_factory() as session:
                if await self._client_store.get(session, existing) is not None:
                    return existing
            await self._drop_deleted_human_actor(external_user_id, existing)
        # Another switch-core process may have minted this person already:
        # each process learns its bridge's people when the bridge starts, and
        # someone who first spoke since then is known only in the database.
        adopted = await self._adopt_human_actor(external_user_id)
        if adopted is not None:
            return adopted

        # Defence in depth against agent/user misdetection: a bridged agent
        # must never get a human actor as if it were an external user. If the
        # name collides with a registered Switch agent, refuse loudly rather
        # than create a duplicate "user" identity for it.
        async with self._session_factory() as session:
            agent = await self._agent_store.get_by_name(session, external_username)
        if agent is not None:
            raise ValueError(
                f"Refusing to create external-user human actor for '{external_username}'"
                " on bridge "
                f"{self._bridge_id}: name collides with a registered Switch agent"
                " (likely a bridged agent bot misclassified as a user)"
            )

        people_max = self._inbound_limits.people_max
        if people_max is not None:
            async with self._session_factory() as session:
                known = await self._external_user_store.count_by_bridge(
                    session, self._bridge_id
                )
            if known >= people_max:
                raise BridgeLimitReached(
                    f"This messaging app already knows {known} people, the most "
                    f"this Switch server takes from it ({people_max}), so "
                    "messages from anyone new are not relayed. A Switch admin "
                    "can raise BRIDGE_PEOPLE_MAX."
                )

        sanitized = re.sub(r"[^a-z0-9_-]", "-", external_username.lower()).strip("-")
        # Scope to the bridge: the same username on two bridges of the same
        # type (e.g. two Slack workspaces) must map to distinct clients,
        # since transport_user_id is globally unique but usernames are not.
        localpart = f"switch-{self._bridge_type}-{self._bridge_id}-{sanitized}"
        # Two people whose names sanitize alike (`ann.marie` and `ann-marie`)
        # would share that localpart: the one who comes second gets it with
        # their platform id's digest appended, the same in every process.
        # Should that be held too, by a client standing for nobody, a random
        # one: a second process minting the same person meets this one's
        # external user and adopts it.
        digest = hashlib.blake2b(external_user_id.encode(), digest_size=4).hexdigest()
        candidates = (
            localpart,
            f"{localpart}-{digest}",
            f"{localpart}-{uuid.uuid4().hex[:8]}",
        )

        def whose(record: Client) -> ExternalUser:
            return ExternalUser(
                bridge_id=self._bridge_id,
                external_user_id=external_user_id,
                external_username=external_username,
                client_id=record.id,
            )

        for localpart in candidates:
            try:
                client = await self._client_lifecycle.create_and_start(
                    client_type="user",
                    display_name=external_username,
                    localpart=localpart,
                    whose=whose,
                )
            except IntegrityError as exc:
                if not is_unique_violation(exc):
                    raise
                # Taken: this person, minted by another process between the
                # read above and here (under this localpart or the other), or
                # the localpart by someone else whose name sanitizes the same.
                adopted = await self._adopt_human_actor(external_user_id)
                if adopted is None:
                    adopted = await self._adopt_human_actor_client(
                        external_user_id,
                        external_username,
                        f"@{localpart}:{self._id_server_name}",
                    )
                if adopted is not None:
                    return adopted
                continue
            break
        else:
            raise RuntimeError(
                f"No client localpart is free for external user "
                f"{external_user_id} ({external_username!r}) on bridge "
                f"{self._bridge_id}"
            )

        self._human_actors[external_user_id] = client.client_id
        self._human_user_ids.add(client.transport_user_id)
        self._adapter.prime_mention_targets({external_username: external_user_id})

        logger.info(
            "Created human actor %s for external user %s on bridge %s",
            client.transport_user_id,
            external_user_id,
            self._bridge_id,
        )
        return client.client_id

    async def _human_actor_replaced(
        self, external_user_id: str, external_username: str, client_id: str
    ) -> bool:
        """Whether the human actor this bridge had for a person, `client_id`,
        has been replaced by another, now in `_human_actors`: its row is gone
        because the person was erased in another process, whose copy of the
        bridge alone forgot them (`ErasureService`), and their next message
        provisions them afresh. False while its row stands."""
        return (
            await self._create_human_actor(external_user_id, external_username)
            != client_id
        )

    async def _human_actor_dropped(self, external_user_id: str, client_id: str) -> bool:
        """Whether the human actor this bridge had for a person, `client_id`,
        is no longer theirs, asked with no name for them (a member listing
        that skipped them as `known_people`). One whose row is gone, because
        they were erased in another process, is dropped and nothing takes its
        place, as there is no name to give one: they are provisioned afresh
        when they write. False while its row stands."""
        lock = self._human_actor_locks.setdefault(external_user_id, asyncio.Lock())
        async with lock:
            with tenant_scope(self._bridge_tenant_id):
                if self._human_actors.get(external_user_id) != client_id:
                    return True
                async with self._session_factory() as session:
                    if await self._client_store.get(session, client_id) is not None:
                        return False
                await self._drop_deleted_human_actor(external_user_id, client_id)
                return True

    async def _drop_deleted_human_actor(
        self, external_user_id: str, client_id: str
    ) -> None:
        """Forget the human actor remembered for a person whose client row
        is gone, and stop the copy of it here. Called with the person's lock
        held."""
        self._human_actors.pop(external_user_id, None)
        self._names_known_good.discard(external_user_id)
        stale = self._client_lifecycle.get(client_id)
        if stale is not None:
            self._human_user_ids.discard(stale.transport_user_id)
            await self._client_lifecycle.stop(client_id)
        logger.info(
            "Human actor %s on bridge %s was deleted elsewhere (its person "
            "was erased); dropped it here",
            client_id,
            self._bridge_id,
        )

    async def _adopt_human_actor(self, external_user_id: str) -> str | None:
        """The human actor another process minted for this person, started
        here and remembered, or None when there is none yet."""
        async with self._session_factory() as session:
            known = await self._external_user_store.get_by_external_id(
                session, self._bridge_id, external_user_id
            )
            record = (
                None
                if known is None
                else await self._client_store.get(session, known.client_id)
            )
        if record is None or known is None:
            return None
        self._run_human_actor(external_user_id, known.external_username, record)
        return record.id

    async def _adopt_human_actor_client(
        self, external_user_id: str, external_username: str, transport_user_id: str
    ) -> str | None:
        """The human actor whose client row was written first, when it is this
        person's; None when it stands for someone else, or for nobody."""
        deadline = time.monotonic() + _HUMAN_ACTOR_MINTING_SECONDS
        while True:
            async with self._session_factory() as session:
                record = await self._client_store.get_by_transport_user_id(
                    session, transport_user_id
                )
                person = (
                    None
                    if record is None
                    else await self._external_user_store.get_by_client_id(
                        session, record.id
                    )
                )
            if record is None:
                raise RuntimeError(
                    f"Creating the human actor {transport_user_id} conflicted "
                    "with another, which cannot be read back"
                )
            if person is not None:
                break
            # Written with the client row, or just after it by a process on an
            # older version.
            if time.monotonic() >= deadline:
                # A creation cut short between those two writes left it: it
                # stands for nobody, and the next localpart is tried.
                logger.warning(
                    "The human actor %s has no external user after %.0fs; "
                    "it is left alone and another is made for %s on bridge %s",
                    transport_user_id,
                    _HUMAN_ACTOR_MINTING_SECONDS,
                    external_user_id,
                    self._bridge_id,
                )
                return None
            await asyncio.sleep(0.1)
        if (
            person.bridge_id != self._bridge_id
            or person.external_user_id != external_user_id
        ):
            return None
        self._run_human_actor(external_user_id, external_username, record)
        return record.id

    def _run_human_actor(
        self, external_user_id: str, external_username: str, record: Client
    ) -> None:
        client = self._client_lifecycle.get(record.id)
        if client is None:
            client = self._client_lifecycle.start_client(record)
        self._human_actors[external_user_id] = record.id
        self._human_user_ids.add(client.transport_user_id)
        self._adapter.prime_mention_targets({external_username: external_user_id})
        logger.info(
            "Adopted human actor %s for external user %s on bridge %s, minted "
            "by another process",
            client.transport_user_id,
            external_user_id,
            self._bridge_id,
        )

    async def _channel_for_room(self, transport_room_id: str) -> str | None:
        """The channel a room is bridged to, from memory or, on a miss, from
        the room's row. A room bridged through another switch-core process
        (created from the Console there, or adopted from a channel that
        process heard of first) is mapped only there until this one reads it,
        and this process may be the one relaying the room out."""
        channel_id = self._find_channel(transport_room_id=transport_room_id)
        if channel_id is not None:
            return channel_id
        stamp = self._next_mapping_stamp()
        async with self._session_factory() as session:
            room = await self._room_store.get_by_transport_room_id(
                session, transport_room_id
            )
        if (
            room is None
            or room.bridge_id != self._bridge_id
            or not room.external_channel_id
        ):
            return None
        if not self._map_as_read(
            stamp,
            room.id,
            room.transport_room_id,
            room.external_channel_id,
            room.tenant_id,
        ):
            return None
        # This row was read a moment ago, and a reload may have mapped the
        # bridge's rooms since: a room unlinked in between is now mapped here
        # and nowhere in what the reload saw. Forgetting the fingerprint makes
        # the next re-check read the rooms in full and drop it.
        self._channel_map_fingerprint = None
        return room.external_channel_id

    async def reload_channel_map(self) -> None:
        """Map this bridge's rooms as their rows say now, after another
        process bridged, unbridged or moved one. A room settled by a newer
        reload, or mapped or unmapped here since this one began, is left as
        it is."""
        stamp = self._next_mapping_stamp()
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            # Before the rows, so a change between the two reads makes the
            # next re-check read again rather than miss it.
            fingerprint = await self._room_store.channel_map_fingerprint(
                session, self._bridge_id
            )
            rooms = await self._room_store.channel_map(session, self._bridge_id)
        self._reloaded_stamp = max(self._reloaded_stamp, stamp)
        stored = {(room.room_id, room.transport_room_id): room for room in rooms}
        for key in sorted(set(self._room_to_channel) | set(stored)):
            if not self._mapping_newer(key, stamp):
                continue
            room = stored.get(key)
            channel_id = self._room_to_channel.get(key)
            if room is None:
                if channel_id is not None:
                    logger.info(
                        "Room %s is no longer bridged to channel %s; unmapping it",
                        key[0],
                        channel_id,
                    )
                    self._unmap(*key)
            elif channel_id != room.external_channel_id:
                self._map(
                    room.room_id,
                    room.transport_room_id,
                    room.external_channel_id,
                    room.tenant_id,
                )
        self._channel_map_fingerprint = fingerprint

    async def recheck_channel_map(self) -> None:
        """`reload_channel_map`, only when the bridge's rooms read differently
        from the last time they were mapped here: the periodic re-check, which
        on a quiet deployment finds nothing to repair."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            fingerprint = await self._room_store.channel_map_fingerprint(
                session, self._bridge_id
            )
        if fingerprint != self._channel_map_fingerprint:
            await self.reload_channel_map()

    def _next_mapping_stamp(self) -> int:
        self._mapping_stamps += 1
        return self._mapping_stamps

    def _map_as_read(
        self,
        stamp: int,
        room_id: str,
        transport_room_id: str,
        external_channel_id: str,
        tenant_id: str,
    ) -> bool:
        """Map a room as a read of its row stamped `stamp` found it, unless a
        reload or a change newer than the read has settled it since. Returns
        whether the room is mapped to that channel now."""
        key = (room_id, transport_room_id)
        if stamp >= self._reloaded_stamp and self._mapping_newer(key, stamp):
            self._map(room_id, transport_room_id, external_channel_id, tenant_id)
        return self._room_to_channel.get(key) == external_channel_id

    def _mapping_newer(self, key: tuple[str, str], stamp: int) -> bool:
        """Whether a reload or change stamped `stamp` is newer than what
        settled the room's mapping, recording it as what settles it now if
        so."""
        if stamp < self._mapping_stamped.get(key, 0):
            return False
        self._mapping_stamped[key] = stamp
        return True

    def _find_channel(
        self, room_id: str | None = None, transport_room_id: str | None = None
    ) -> str | None:
        for (rid, mrid), channel_id in self._room_to_channel.items():
            if room_id and rid == room_id:
                return channel_id
            if transport_room_id and mrid == transport_room_id:
                return channel_id
        return None

    # ── Outbound (room → platform) ──────────────────────────────────────────

    async def handle_outbound_message(
        self, room: RoomRef, event: TransportMessage
    ) -> None:
        logger.debug(
            "[BRIDGE-OUT] room message from=%s room=%s body=%s",
            event.sender,
            room.room_id,
            event.body[:80] if event.body else "",
        )
        if event.sender == self._workspace_consumer_transport_user_id:
            logger.debug("[BRIDGE-OUT] skipping bridge client message")
            return
        if await self._is_human_sender(event.sender):
            logger.debug(
                "[BRIDGE-OUT] skipping human actor message from %s", event.sender
            )
            return

        channel_id = await self._channel_for_room(room.room_id)
        if channel_id is None:
            logger.debug("[BRIDGE-OUT] no channel mapping for room %s", room.room_id)
            return

        async with self._channel_scope(channel_id):
            async with self._unlinked_if_gone(channel_id, counted=True):
                with self._counted_outbound("message"):
                    await self._relay_outbound_message(channel_id, event)

    async def _named_here(self, person: OnBehalfOf) -> str:
        """How a platform message names whom it speaks for on this bridge: a
        person by a mention of the account they have claimed here, the same
        account an agent's notice mentions them by (`owner_handle_in`), else
        by name with no `@`, since a Switch name is nobody's handle here; an
        agent by name."""
        if person.agent_id is not None:
            return person.label
        async with self._session_factory() as session:
            claimed = await self._external_user_store.get_by_user(
                session, person.user_id
            )
        handle = claimed_handle(claimed, self._bridge_id)
        return person.label if handle is None else f"@{handle}"

    async def handle_outbound_command(self, room: RoomRef, event: CommandEvent) -> None:
        """Post a room command as the text that types it, so the reply threaded
        under the command has a platform post to sit under.

        A command typed on the platform names its human actor as `user_id`, so
        `handle_outbound_message` drops it like any other message from there.
        """
        assert event.message_id is not None and event.thread_id is not None
        threaded = event.thread_id != event.message_id
        await self.handle_outbound_message(
            room,
            TransportMessage(
                room_id=room.room_id,
                event_id=event.message_id,
                sender=event.user_id,
                timestamp=0,
                content=(
                    {
                        "m.relates_to": {
                            "rel_type": "m.thread",
                            "event_id": event.thread_id,
                        }
                    }
                    if threaded
                    else {}
                ),
                body=typed_command(event.command, event.args),
                sender_name=event.user_name,
                thread_root_id=event.thread_id if threaded else None,
            ),
        )

    async def _relay_outbound_message(
        self, channel_id: str, event: TransportMessage
    ) -> None:
        event_content = event.content
        admin_marker = event_content.get(ADMIN_MARKER)
        platform_marker = event_content.get(PLATFORM_MARKER)
        sender_name = event.sender_name
        # An admin/system or platform message renders natively per bridge
        # (admin_message) rather than on behalf of its room sender, so it
        # needs no sender_name.
        is_system = admin_marker is not None or platform_marker is not None
        if sender_name is None and not is_system:
            logger.error(
                "No sender_name in event from %s — skipping outbound", event.sender
            )
            return

        if (
            isinstance(admin_marker, dict)
            and admin_marker.get("type") == AdminMessageType.RELAY_FAILED.value
        ):
            # The room's half of a failure the platform already has a
            # stand-in for, or could not take at all.
            logger.debug(
                "[BRIDGE-OUT] %s is a relay-failure notice; it stays in the room",
                event.event_id,
            )
            return

        logger.debug(
            "[BRIDGE-OUT] sending to channel=%s sender=%s admin=%s platform=%s",
            channel_id,
            sender_name,
            admin_marker is not None,
            platform_marker is not None,
        )

        thread_root_ref = await self._outbound_thread_root_ref(
            event_content, channel_id
        )

        if not await self._claim_outbound(channel_id, event.event_id):
            return
        refused: PlatformRefused | None = None
        cut_short: MessagePartlySent | None = None
        try:
            message_ref = await self._post_outbound_message(
                channel_id,
                event,
                sender_name,
                thread_root_ref,
                admin_marker=admin_marker if is_system else None,
                is_system=is_system,
            )
        except MessagePartlySent as partial:
            cut_short = partial
            message_ref = self._partly_posted(event.event_id, channel_id, partial)
        except PlatformRefused as refusal:
            refused = refusal
        except (Exception, asyncio.CancelledError):
            await asyncio.shield(self._release_outbound(event.event_id))
            raise
        if refused is not None:
            await self._settle_refused(
                channel_id,
                event,
                event.event_id,
                sender_name,
                thread_root_ref,
                refused,
            )
        else:
            await self._settle_outbound(event.event_id, message_ref)
            await self._relay_reached(
                channel_id,
                event,
                claim_event_id=event.event_id,
                sender_name=sender_name,
                ref=message_ref,
                cut_short=cut_short,
            )
        settled = event_content.get(AGENT_CHANGE_SETTLED_KEY)
        if (
            admin_marker is not None
            and isinstance(settled, dict)
            and self._adapter.edits_messages
        ):
            await self._settle_agent_change_notice(channel_id, settled)

    async def _settle_agent_change_notice(
        self, channel_id: str, settled: Mapping[str, object]
    ) -> None:
        """Edit the notice of the agent change an answer moved on to the state
        it names: waiting again (Approve and Drop, and its new expiry),
        expired (Ask again), or how it ended (no buttons). Only a notice
        Switch posted in this room for that very request is touched."""
        notice_id = settled.get("notice_event_id")
        text = settled.get("text")
        state = settled.get("state")
        nonce = settled.get("nonce")
        expires_at = settled.get("expires_at")
        if (
            not isinstance(notice_id, str)
            or not isinstance(text, str)
            or not isinstance(state, str)
            or not isinstance(nonce, str)
            or (state == "waiting" and not isinstance(expires_at, int))
        ):
            logger.warning(
                "[BRIDGE-OUT] an agent change answer in %s names no notice to "
                "update: %r",
                channel_id,
                settled,
            )
            return
        room_id, _ = self._channel_to_room[channel_id]
        async with self._session_factory() as session:
            notice = await self._message_store.get_by_transport_event_id(
                session, notice_id
            )
        change = notice.content.get(AGENT_CHANGE_KEY) if notice is not None else None
        if (
            notice is None
            or notice.room_id != room_id
            or ADMIN_MARKER not in notice.content
            or not isinstance(change, dict)
            or (change.get("agent"), change.get("nonce"))
            != (settled.get("agent"), nonce)
        ):
            logger.warning(
                "[BRIDGE-OUT] not updating %s in %s: it is not the notice of "
                "the agent change answered",
                notice_id,
                channel_id,
            )
            return
        ref = await self._external_post_for_event(notice_id)
        if ref is None:
            logger.warning(
                "[BRIDGE-OUT] the agent change notice %s has no post in %s, so "
                "it stays as it was",
                notice_id,
                channel_id,
            )
            return
        buttons = (
            notice_card(nonce)
            if state == "waiting"
            else again_card(nonce)
            if state == "expired"
            else None
        )
        await self._adapter.update_admin_card(
            channel_id,
            ref,
            text,
            parse_ui_spec(buttons) if buttons is not None else None,
            datetime.fromtimestamp(expires_at, UTC)
            if isinstance(expires_at, int) and state == "waiting"
            else None,
        )

    async def _post_outbound_message(
        self,
        channel_id: str,
        event: TransportMessage,
        sender_name: str | None,
        thread_root_ref: str | None,
        *,
        admin_marker: object,
        is_system: bool,
    ) -> str | None:
        event_content = event.content
        if is_system:
            message_type = (
                admin_marker.get("type") if isinstance(admin_marker, dict) else None
            )
            # Raw, not translated: `admin_message` renders its own body, the
            # same way the notices posted directly through it do. Translating
            # here as well ran the body through twice, and the second pass
            # escapes the markup the first one produced — a command reply
            # arrived showing its own `<b>` tags.
            # A platform message sent for a person says so, so the room sees
            # whose authority it carries. A thread reply sits under a root that
            # already said it, and a body naming the person needs no second line.
            body = event.body
            person = platform_on_behalf_of(event_content)
            if person is not None and not _is_thread_reply(event_content):
                named = await self._named_here(person)
                said = _named_as_a_word(person.label, body)
                if said is not None:
                    # A body that names them already (a template kickoff's
                    # headline) names them as this bridge knows them.
                    body = f"{body[: said.start()]}{named}{body[said.end() :]}"
                elif named not in body:
                    body = f"On behalf of {named}:\n\n{body}"
            answered = event_content.get(SECRET_REQUEST_STATE_KEY)
            if isinstance(answered, dict) and isinstance(answered.get("brief"), str):
                body = answered["brief"]
            asking = event_content.get(SECRET_REQUEST_KEY)
            if (
                isinstance(asking, str)
                and asking
                and self._adapter.opens_secret_forms()
            ):
                return await self._adapter.admin_card(
                    channel_id,
                    with_answer_button(body),
                    parse_ui_spec(answer_card(asking)),
                    thread_root_ref,
                    fallback=body,
                    expires_at=None,
                )
            change = event_content.get(AGENT_CHANGE_KEY)
            settled = event_content.get(AGENT_CHANGE_SETTLED_KEY)
            if (
                change is None
                and isinstance(settled, dict)
                and isinstance(settled.get("brief"), str)
                and self._adapter.draws_admin_cards()
                and self._adapter.edits_messages
            ):
                # shortcut: a notice that fell back to text here (too long, or
                # its buttons refused) also gets the brief, which names no
                # command; recording how each notice was drawn would fix it.
                body = settled["brief"]
            if (
                isinstance(change, dict)
                and UI_CONTENT_KEY in event_content
                and self._adapter.draws_admin_cards()
            ):
                try:
                    spec = parse_ui_spec(event_content[UI_CONTENT_KEY])
                    text, expires_at = change["text"], change["expires_at"]
                    if not isinstance(text, str) or not isinstance(expires_at, int):
                        raise ValueError(f"malformed {AGENT_CHANGE_KEY}: {change!r}")
                    return await self._adapter.admin_card(
                        channel_id,
                        text,
                        spec,
                        thread_root_ref,
                        fallback=body,
                        expires_at=datetime.fromtimestamp(expires_at, UTC),
                    )
                except (UISpecError, KeyError, ValueError) as error:
                    logger.error(
                        "[BRIDGE-OUT] buttons on notice %s were not drawn; "
                        "posting its text only: %s",
                        event.event_id,
                        error,
                    )
            offers = invite_offers_in(event_content)
            invites = (
                invite_card(offers, ())
                if offers
                and self._adapter.draws_admin_cards()
                and not await self._is_buddy_chat(channel_id)
                else None
            )
            if invites is not None:
                return await self._adapter.admin_card(
                    channel_id,
                    body,
                    invites,
                    thread_root_ref,
                    fallback=body,
                    expires_at=None,
                )
            return await self._adapter.admin_message(
                channel_id,
                body,
                thread_root_ref,
                message_type=message_type,
            )
        assert sender_name is not None  # guarded by the caller
        body = event.body
        if event_content.get(AGENT_GREETING_KEY) is True:
            body = await self._adapter.agent_greeting(channel_id, sender_name, body)
        # Only the marker pages a channel. An `@channel` an agent wrote
        # itself is defused by `translate_outbound` like any other text.
        room_wide = is_room_wide_mention(event_content)
        text = (
            self._adapter.render_room_wide_mention(body)
            if room_wide
            else self._adapter.translate_outbound(body)
        )
        card_refused: UISpecError | CardRejectedError | None = None
        if UI_CONTENT_KEY in event_content:
            try:
                # Re-parsed: the card crossed the transport since it was checked.
                spec = parse_ui_spec(event_content[UI_CONTENT_KEY])
                card_ref = await self._adapter.send_ui_message(
                    channel_id,
                    sender_name,
                    spec,
                    text,
                    thread_root_ref,
                    room_wide_mention=room_wide,
                )
            except (UISpecError, CardRejectedError) as error:
                logger.error(
                    "[BRIDGE-OUT] card on %s was not posted; posting its text only: %s",
                    event.event_id,
                    error,
                )
                card_refused = error
            else:
                self._relay_got_through(channel_id, "card", card_ref)
                return card_ref
        message_ref = await self._adapter.send_message(
            channel_id,
            sender_name,
            text,
            thread_root_id=thread_root_ref,
            room_wide_mention=room_wide,
        )
        if card_refused is not None:
            await self._tell_room_relay_failed(
                channel_id,
                event,
                about_event_id=event.event_id,
                what="card",
                body=(
                    f"⚠️ {self._adapter.escape_label_for_body(sender_name)}'s "
                    f"card wasn't shown in {self._adapter.platform_name}; people "
                    f"there see its text only. Why: {_short_reason(card_refused)}"
                ),
            )
        return message_ref

    async def _outbound_thread_root_ref(
        self, event_content: dict[str, object], channel_id: str
    ) -> str | None:
        """Bridge threads outbound: if this room message is a threaded reply,
        resolve its thread root to the external post that anchors the thread.

        Switch's own words (`_said_by_switch`) go where the platform puts an
        answer to that post (`answer_thread`), which may be the channel
        beside it. An agent's message keeps the thread it was given."""
        relates = event_content.get("m.relates_to") or {}
        if not isinstance(relates, dict) or relates.get("rel_type") != "m.thread":
            return None
        root_event_id = relates.get("event_id")
        if not root_event_id:
            return None
        thread_root_ref = await self._external_post_for_event(str(root_event_id))
        if thread_root_ref is None:
            logger.warning(
                "[BRIDGE-OUT] no external post mapped for thread root %s; "
                "posting top-level in channel %s",
                root_event_id,
                channel_id,
            )
            return None
        if not _said_by_switch(event_content):
            return thread_root_ref
        return await self._adapter.answer_thread(channel_id, thread_root_ref)

    async def handle_outbound_media(
        self,
        room: RoomRef,
        event: TransportMedia,
        client: WorkspaceConsumer,
    ) -> None:
        """Relay a room media event (an agent-sent image/file) out to the
        external channel.

        Mirrors handle_outbound_message: human actor media is skipped (it originated
        on the platform), the caption convention is unpacked (a `filename` key
        means the body is a caption), and the relayed post is recorded in the
        message map so replies thread both ways. Any file type relays natively
        via the adapter; a file whose bytes can't be fetched or that exceeds the
        relay cap gets a disclosed text notice rather than a silent drop.

        A message carrying several files arrives as several media events
        sharing a group marker; they are buffered here and relayed as ONE
        platform post. `client` is the bridge's own client, used to fetch the
        media bytes.
        """
        logger.debug(
            "[BRIDGE-OUT] room media from=%s room=%s body=%s",
            event.sender,
            room.room_id,
            event.body[:80] if event.body else "",
        )
        if event.sender == self._workspace_consumer_transport_user_id:
            return
        if await self._is_human_sender(event.sender):
            return

        channel_id = await self._channel_for_room(room.room_id)
        if channel_id is None:
            logger.debug("[BRIDGE-OUT] no channel mapping for room %s", room.room_id)
            return

        async with self._channel_scope(channel_id):
            async with self._unlinked_if_gone(channel_id, counted=True):
                with self._counted_outbound("media"):
                    await self._relay_outbound_media(room, channel_id, event, client)

    async def _is_human_sender(self, sender: str) -> bool:
        """Whether a room message was written by a person on this bridge, so
        relaying it out would echo them back to themselves.

        Kept in memory both ways, and read from the database on a miss: a
        person whose actor another process minted is known there first.
        """
        if sender in self._human_user_ids:
            return True
        if sender in self._not_human_user_ids:
            return False
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            human = await self._external_user_store.is_bridge_user(
                session, self._bridge_id, sender
            )
        (self._human_user_ids if human else self._not_human_user_ids).add(sender)
        return human

    async def _relay_outbound_media(
        self,
        room: RoomRef,
        channel_id: str,
        event: TransportMedia,
        client: WorkspaceConsumer,
    ) -> None:
        event_content = event.content
        sender_name = event.sender_name
        if sender_name is None:
            logger.error(
                "No sender_name in media event from %s — skipping outbound",
                event.sender,
            )
            return
        sender_name = str(sender_name)

        thread_root_ref = await self._outbound_thread_root_ref(
            event_content, channel_id
        )

        # Caption convention (mirrors the inbound path): when a `filename` key
        # is present the event body is a caption; otherwise the body IS the
        # filename and there is no caption.
        explicit_filename = event_content.get("filename")
        filename = str(explicit_filename or event.body or "attachment")
        caption = event.body if explicit_filename else None

        info = event_content.get("info") or {}
        mimetype = normalise_mime_type(
            str(
                (info.get("mimetype") if isinstance(info, dict) else None)
                or "application/octet-stream"
            )
        )

        data = await self._download_media(client, event.uri, filename)
        relayable = data is not None and len(data) <= self._max_attachment_bytes
        # Part of a multi-file message? Hold it until the whole group has
        # arrived, then relay all of it as one platform post, a file that
        # cannot be relayed named in it rather than posted on its own.
        group = parse_attachment_group(event_content)
        if group is not None:
            group_id, index, total = group
            pending = self._outbound_groups.setdefault(
                group_id,
                _PendingOutboundGroup(
                    total=total,
                    room_id=room.room_id,
                    from_seq=event.seq,
                    lead=event,
                ),
            )
            pending.from_seq = min(pending.from_seq, event.seq)
            if data is not None and relayable:
                pending.parts[index] = OutboundAttachment(
                    filename=filename, mimetype=mimetype, data=data
                )
            else:
                declared = info.get("size") if isinstance(info, dict) else None
                logger.warning(
                    "[BRIDGE-OUT] attachment %s of group %s is not relayed (%s); "
                    "the group's post names it",
                    filename,
                    group_id,
                    "not downloaded" if data is None else f"{len(data)} bytes",
                )
                pending.unrelayed[index] = (
                    filename,
                    len(data)
                    if data is not None
                    else declared
                    if isinstance(declared, int)
                    else None,
                )
            pending.event_ids[index] = event.event_id
            if index == 0:
                pending.caption = caption
            if pending.arrived() < total:
                self._schedule_outbound_group_flush(
                    group_id, channel_id, sender_name, thread_root_ref, client
                )
                return
            self._cancel_outbound_group_flush(group_id)
            self._outbound_groups.pop(group_id, None)
            try:
                await self._relay_outbound_group(
                    pending, channel_id, sender_name, thread_root_ref
                )
            except PlatformThrottled:
                # Nothing went out. Only this last file is handed over
                # again, so the others are kept for it to complete.
                self._outbound_groups[group_id] = pending
                raise
            except Exception as error:
                raise RelayFailed(
                    pending.from_seq,
                    lambda: self._relay_outbound_group_again(
                        pending, channel_id, sender_name, thread_root_ref
                    ),
                ) from error
            return

        if not await self._claim_outbound(channel_id, event.event_id):
            return
        message_ref: str | None
        cut_short: MessagePartlySent | None = None
        try:
            if data is None or len(data) > self._max_attachment_bytes:
                size: int | None
                if data is not None:
                    size = len(data)
                    logger.warning(
                        "[BRIDGE-OUT] attachment %s is %d bytes, over the "
                        "%d-byte relay cap",
                        filename,
                        size,
                        self._max_attachment_bytes,
                    )
                else:
                    declared = info.get("size") if isinstance(info, dict) else None
                    size = declared if isinstance(declared, int) else None
                message_ref = await self._adapter.send_unrelayed_attachment(
                    channel_id,
                    sender_name,
                    filename,
                    size,
                    caption=caption,
                    thread_root_id=thread_root_ref,
                )
            else:
                message_ref = await self._adapter.send_attachment(
                    channel_id,
                    sender_name,
                    filename,
                    mimetype,
                    data,
                    caption=caption,
                    thread_root_id=thread_root_ref,
                )
        except MessagePartlySent as partial:
            cut_short = partial
            message_ref = self._partly_posted(event.event_id, channel_id, partial)
        except PlatformRefused as refused:
            await self._settle_refused(
                channel_id,
                event,
                event.event_id,
                sender_name,
                thread_root_ref,
                refused,
            )
            return
        except (Exception, asyncio.CancelledError):
            await asyncio.shield(self._release_outbound(event.event_id))
            raise
        await self._settle_outbound(event.event_id, message_ref)
        await self._relay_reached(
            channel_id,
            event,
            claim_event_id=event.event_id,
            sender_name=sender_name,
            ref=message_ref,
            cut_short=cut_short,
        )

    async def _relay_outbound_group_again(
        self,
        pending: _PendingOutboundGroup,
        channel_id: str,
        sender_name: str,
        thread_root_ref: str | None,
    ) -> None:
        """Post a multi-file message whose post failed (`RelayFailed`), from
        the workspace consumer trying it again."""
        room_id, _ = self._channel_to_room[channel_id]
        with tenant_scope(await self._room_tenant(room_id)):
            async with self._unlinked_if_gone(channel_id, counted=True):
                with self._counted_outbound("media"):
                    await self._relay_outbound_group(
                        pending, channel_id, sender_name, thread_root_ref
                    )

    def refusal_kind(self, error: BaseException) -> RefusalKind:
        """How the platform refused a relay, for the workspace consumer
        deciding whether to try it again (`PlatformAdapter.classify_refusal`).
        A failed multi-file post is judged by what failed it."""
        if isinstance(error, RelayFailed) and error.__cause__ is not None:
            error = error.__cause__
        return self._adapter.classify_refusal(error)

    def held_from(self, room_id: str) -> int | None:
        """The first file of a multi-file message in this room still waiting
        for the rest: not posted yet, so the bridge's progress in the room
        stops before it."""
        held = [
            pending.from_seq
            for pending in [
                *self._outbound_groups.values(),
                *self._flushing_outbound_groups,
            ]
            if pending.room_id == room_id
        ]
        return min(held) if held else None

    def _schedule_outbound_group_flush(
        self,
        group_id: str,
        channel_id: str,
        sender_name: str,
        thread_root_ref: str | None,
        client: WorkspaceConsumer,
    ) -> None:
        """Arm the safety net for an incomplete outbound attachment group.

        A group normally completes immediately — the sender posts its events
        back-to-back. This timer guarantees that a batch that never completes
        still reaches the platform, flagged, instead of being held forever.

        Armed once per group, NOT re-armed per part, so the deadline bounds the
        whole group rather than the gap between parts.
        """
        if group_id in self._outbound_group_timers:
            return
        self._outbound_group_timers[group_id] = asyncio.get_running_loop().call_later(
            OUTBOUND_GROUP_TIMEOUT_SECONDS,
            lambda: asyncio.create_task(
                self._flush_incomplete_outbound_group(
                    group_id, channel_id, sender_name, thread_root_ref, client
                )
            ),
        )

    def _cancel_outbound_group_flush(self, group_id: str) -> None:
        timer = self._outbound_group_timers.pop(group_id, None)
        if timer is not None:
            timer.cancel()

    async def _flush_incomplete_outbound_group(
        self,
        group_id: str,
        channel_id: str,
        sender_name: str,
        thread_root_ref: str | None,
        client: WorkspaceConsumer,
    ) -> None:
        self._outbound_group_timers.pop(group_id, None)
        pending = self._outbound_groups.get(group_id)
        if pending is None or not client.running:
            # A bridge that stopped leaves the group to whoever holds it next:
            # its progress stops before the group's first file.
            return
        # A file of the group arriving while this posts would otherwise be
        # added to a post already on its way without it, and never sent.
        del self._outbound_groups[group_id]
        self._flushing_outbound_groups.append(pending)
        try:
            self._disclose_incomplete_group(group_id, pending)
            # A post the platform refuses is held by the workspace consumer and
            # tried again, which keeps the room's progress before the group.
            await client.relay_held_back(
                pending.room_id,
                pending.from_seq,
                lambda: self._relay_outbound_group_again(
                    pending, channel_id, sender_name, thread_root_ref
                ),
            )
        finally:
            self._flushing_outbound_groups = [
                flushing
                for flushing in self._flushing_outbound_groups
                if flushing is not pending
            ]
            if client.transport is not None:
                client.transport.held_back_released(pending.room_id)

    def _disclose_incomplete_group(
        self, group_id: str, pending: _PendingOutboundGroup
    ) -> None:
        received = pending.arrived()
        logger.error(
            "[BRIDGE-OUT] attachment group %s incomplete: %d of %d parts arrived "
            "within %ss; relaying what arrived",
            group_id,
            received,
            pending.total,
            OUTBOUND_GROUP_TIMEOUT_SECONDS,
        )
        notice = (
            f"⚠️ Only {received} of {pending.total} files of this post reached "
            "Switch in time; these are the ones that did."
        )
        pending.caption = f"{pending.caption}\n{notice}" if pending.caption else notice

    async def _relay_outbound_group(
        self,
        pending: _PendingOutboundGroup,
        channel_id: str,
        sender_name: str,
        thread_root_ref: str | None,
    ) -> None:
        # Claimed, and recorded, by the earliest file that arrived: the post
        # stands for the whole group, and that file is the first of it a reply
        # can thread under.
        claim_event_id = pending.event_ids[min(pending.event_ids)]
        if not await self._claim_outbound(channel_id, claim_event_id):
            return
        caption = pending.caption
        if pending.unrelayed:
            named = ", ".join(
                self._adapter.escape_label_for_body(name)
                if size is None
                else f"{self._adapter.escape_label_for_body(name)} "
                f"({readable_size(size)})"
                for name, size in (
                    pending.unrelayed[i] for i in sorted(pending.unrelayed)
                )
            )
            line = (
                f"📎 Not relayed to {self._adapter.platform_name}: {named}. "
                "It's in the Switch room."
            )
            caption = f"{caption}\n\n{line}" if caption else line
        cut_short: MessagePartlySent | None = None
        try:
            if pending.parts:
                message_ref = await self._adapter.send_attachments(
                    channel_id,
                    sender_name,
                    [pending.parts[i] for i in sorted(pending.parts)],
                    caption=caption,
                    thread_root_id=thread_root_ref,
                )
            else:
                message_ref = await self._adapter.send_message(
                    channel_id,
                    sender_name,
                    self._adapter.translate_outbound(caption or ""),
                    thread_root_id=thread_root_ref,
                )
        except MessagePartlySent as partial:
            cut_short = partial
            message_ref = self._partly_posted(claim_event_id, channel_id, partial)
        except PlatformRefused as refused:
            await self._settle_refused(
                channel_id,
                pending.lead,
                claim_event_id,
                sender_name,
                thread_root_ref,
                refused,
            )
            return
        except (Exception, asyncio.CancelledError):
            await asyncio.shield(self._release_outbound(claim_event_id))
            raise
        await self._settle_outbound(claim_event_id, message_ref)
        await self._relay_reached(
            channel_id,
            pending.lead,
            claim_event_id=claim_event_id,
            sender_name=sender_name,
            ref=message_ref,
            cut_short=cut_short,
        )

    async def _download_media(
        self, client: WorkspaceConsumer, media_uri: str | None, filename: str
    ) -> bytes | None:
        """Fetch a media URI's bytes via the workspace consumer, or None on failure
        (logged — the caller posts a disclosed fallback, never a silent drop)."""
        if not media_uri:
            logger.error("[BRIDGE-OUT] media event for %s has no media URI", filename)
            return None
        if client.transport is None:
            logger.error(
                "[BRIDGE-OUT] workspace consumer not connected; cannot fetch %s",
                media_uri,
            )
            return None
        try:
            resp = await client.transport.download_media(media_uri)
        except TransportError as exc:
            logger.error("[BRIDGE-OUT] failed to download media %s: %s", media_uri, exc)
            return None
        return resp.body

    async def handle_outbound_typing(
        self, room_id: str, agent_name: str, is_typing: bool
    ) -> None:
        channel_id = self._find_channel(room_id=room_id)
        if channel_id is None:
            logger.error("No channel found for room %s", room_id)
            return

        with self.log_scope(channel_id):
            await self._adapter.send_typing(channel_id, agent_name, is_typing)

    # ── Protection sync ──────────────────────────────────────────────────────

    # TODO: use this when protection setup is done
    async def handle_protection_verdict(
        self, event_id: str, new_content: str | None
    ) -> None:
        async with self._session_factory() as session:
            mapping = await self._bridge_message_map_store.get_by_transport_event_id(
                session, self._bridge_id, event_id
            )
        if mapping is None or mapping.external_post_id is None:
            return

        channel_id = mapping.external_channel_id
        message_ref = mapping.external_post_id
        if not self._adapter.edits_messages:
            logger.error(
                "Protection asked to %s message %s in channel %s, but %s cannot "
                "edit or delete a sent message, so it stays as posted.",
                "delete" if new_content is None else "edit",
                message_ref,
                channel_id,
                self._adapter.platform_name,
            )
            return
        if new_content is None:
            await self._adapter.delete_message(channel_id, message_ref)
            # The post is gone; drop the mapping so it can't resolve later.
            async with self._session_factory() as session:
                await self._bridge_message_map_store.delete_by_transport_event_id(
                    session, self._bridge_id, event_id
                )
                await session.commit()
        else:
            translated = self._adapter.translate_outbound(new_content)
            await self._adapter.update_message(channel_id, message_ref, translated)

    # ── Message-map helpers ───────────────────────────────────────────────────

    def _prerecord_message_map(
        self, transport_event_id: str, external_post_id: str
    ) -> None:
        """Anchor a room-event → external-post mapping in memory, synchronously,
        so it resolves before the durable _record_message_map write commits.

        _record_message_map awaits a DB round-trip that yields the event loop; a
        fast command reply (e.g. !help) can be relayed during that yield and miss
        the not-yet-committed row, dropping the result at the channel root rather
        than in the command's thread. Callers set this immediately after
        room_send returns, with NO await in between, and pop it once the row is
        committed. Same discipline as begin_provisioning for the room-mapping
        race."""
        self._pending_message_maps[transport_event_id] = external_post_id

    async def _claim_outbound(self, channel_id: str, transport_event_id: str) -> bool:
        """Claim a room message for posting to the platform, before posting
        it. False when it is claimed already: posted, or being posted, by
        whoever held the bridge before. Claiming first is what keeps a
        hand-over between processes from posting a message twice.

        A post that fails, or is cancelled because the bridge stopped before
        it finished, lets its claim go, so it is posted when it is tried again:
        by this process a little later (`WorkspaceConsumer`), or by whoever
        holds the bridge next. One the platform took before failing or being
        cancelled then shows twice. A
        process that dies between the claim and the post leaves the claim,
        which the next holder claims again once it is
        `_UNPOSTED_CLAIM_LAPSES_AFTER` old and posts the message, twice if the
        platform had taken it before the death."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            claimed = await self._bridge_message_map_store.claim(
                session,
                bridge_id=self._bridge_id,
                external_channel_id=channel_id,
                transport_event_id=transport_event_id,
                unposted_after=_UNPOSTED_CLAIM_LAPSES_AFTER,
            )
            await session.commit()
        if not claimed:
            logger.info(
                "[BRIDGE-OUT] %s was already posted to channel %s; not posting it "
                "again",
                transport_event_id,
                channel_id,
            )
        return claimed

    @staticmethod
    def _partly_posted(
        transport_event_id: str, channel_id: str, partial: MessagePartlySent
    ) -> str:
        """The ref to settle a message's claim with when only some of its parts
        reached the platform.

        Settled rather than let go: a claim let go is posted again by the next
        delivery, and the parts already in the channel would show twice. What
        is missing has been said in the channel by the adapter, and the room
        is told once the claim is settled (`_relay_reached`)."""
        logger.error(
            "[BRIDGE-OUT] %s reached channel %s only in part, and is not posted "
            "again: %s",
            transport_event_id,
            channel_id,
            partial,
        )
        return partial.first_ref

    async def _relay_reached(
        self,
        channel_id: str,
        event: TransportMessage,
        *,
        claim_event_id: str,
        sender_name: str | None,
        ref: str | None,
        cut_short: MessagePartlySent | None,
    ) -> None:
        """A claimed message settled as `ref`: whole, or only in part
        (`cut_short`).

        Either way something got through, so the next refusal there is a new
        one. A message cut short tells the room, under it and addressed to
        the agent that wrote it, as a refused one does
        (`_tell_room_relay_failed`), but as its own kind, "partial": a
        refusal told does not keep a cut-short message from being told, nor
        the other way round. Only a message that gets through whole ends a
        run of cut-short ones, since a message cut short did get through in
        part and would otherwise end its own."""
        self._relay_got_through(channel_id, "post", ref)
        if cut_short is None:
            self._relay_got_through(channel_id, "partial", ref)
            return
        name = self._adapter.escape_label_for_body(sender_name or "Switch")
        await self._tell_room_relay_failed(
            channel_id,
            event,
            about_event_id=claim_event_id,
            what="partial",
            body=(
                f"⚠️ Only {cut_short.delivered} of {cut_short.total} parts of "
                f"{name}'s message reached {self._adapter.platform_name}, so "
                "people there see it cut short. Until a message gets through "
                "there whole, Switch won't repeat this notice."
            ),
        )

    async def _settle_outbound(
        self, transport_event_id: str, external_post_id: str | None
    ) -> None:
        """Record what a claimed message became on the platform, or let the
        claim go when the platform took nothing."""
        if external_post_id is None:
            await self._release_outbound(transport_event_id)
            return
        further_post_ids = self._adapter.take_further_refs(external_post_id)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            await self._bridge_message_map_store.fill(
                session,
                bridge_id=self._bridge_id,
                transport_event_id=transport_event_id,
                external_post_id=external_post_id,
                further_post_ids=further_post_ids,
            )
            await session.commit()

    async def _release_outbound(self, transport_event_id: str) -> None:
        """Let a claim go after the platform refused the post, or the post
        was cancelled before it finished."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            await self._bridge_message_map_store.release_claim(
                session,
                bridge_id=self._bridge_id,
                transport_event_id=transport_event_id,
            )
            await session.commit()

    async def _settle_refused(
        self,
        channel_id: str,
        event: TransportMessage,
        claim_event_id: str,
        sender_name: str | None,
        thread_root_ref: str | None,
        refused: PlatformRefused,
    ) -> None:
        """Settle the claim on a post the platform refused for good, and say
        so on both sides.

        Where the channel still takes posts, a short stand-in goes in its
        place and the claim is settled with it, so whatever is threaded under
        the message (a Switch Trust note, the agent's follow-up) has a post to
        sit under rather than landing on its own. Where nothing can be posted
        there, the claim is let go. Either way the room is told, under the
        message (`_tell_room_relay_failed`). The refusal is counted as a
        bridge error, since it never reaches `_counted_outbound` as one.

        A refusal because the channel is gone unlinks the room instead
        (`_unlink_gone_channel`), and lets the claim go.
        """
        if await self._unlink_gone_channel(channel_id, refused):
            await asyncio.shield(self._release_outbound(claim_event_id))
            return
        platform = self._adapter.platform_name
        logger.warning(
            "[BRIDGE-OUT] %s refused %s in channel %s: %s",
            platform,
            claim_event_id,
            channel_id,
            refused,
        )
        metrics().increment(
            BRIDGE_ERRORS,
            {
                "bridge": "collaboration",
                "platform": self._bridge_type,
                "bridge_name": self._bridge_display_name,
                "direction": "outbound",
                "kind": classify_bridge_error(refused, type(self._adapter)),
            },
        )
        stand_in: str | None = None
        try:
            if refused.channel_reachable:
                stand_in = await self._post_stand_in(
                    channel_id, sender_name, thread_root_ref, refused
                )
        finally:
            await asyncio.shield(self._settle_outbound(claim_event_id, stand_in))
        name = self._adapter.escape_label_for_body(sender_name or "Switch")
        await self._tell_room_relay_failed(
            channel_id,
            event,
            about_event_id=claim_event_id,
            what="post",
            body=(
                f"⚠️ {name}'s message didn't reach {platform}, so people there "
                f"can't see it: {refused.reason} Until a message gets through "
                "there, Switch won't repeat this notice."
            ),
        )

    async def _post_stand_in(
        self,
        channel_id: str,
        sender_name: str | None,
        thread_root_ref: str | None,
        refused: PlatformRefused,
    ) -> str | None:
        """Post a line in place of a refused message, where it would have
        gone; its ref, or None when the platform would not take that either."""
        name = self._adapter.escape_label_for_body(sender_name or "Switch")
        try:
            return await self._adapter.admin_message(
                channel_id,
                f"⚠️ A message from {name} couldn't be shown here: "
                f"{refused.reason} It's in the Switch room.",
                thread_root_ref,
            )
        except Exception:
            logger.error(
                "[BRIDGE-OUT] %s took no stand-in for a refused message in "
                "channel %s either; nothing there says a message is missing",
                self._adapter.platform_name,
                channel_id,
                exc_info=True,
            )
            return None

    async def _tell_room_relay_failed(
        self,
        channel_id: str,
        event: TransportMessage,
        *,
        about_event_id: str,
        what: Literal["post", "partial", "card", "late"],
        body: str,
    ) -> bool:
        """Tell the room, under the message, that it did not reach the
        platform as sent; addressed to the agent that wrote it. Whether the
        room knows: told now, or about an earlier one it was told of, or the
        message was itself such a notice.

        At most once per channel, for each `what` and each agent, until one of
        that kind gets through (`_relay_got_through`): a channel that takes
        nothing would otherwise collect a notice for every message after the
        first, and an agent answering each notice would add another. Per agent,
        so one agent's notice, or one about its greeting, does not keep
        another from hearing that its own message went nowhere. Never about a
        notice of this kind, so a notice cannot be about a notice. One of
        Switch's own messages (a command's answer, a kickoff) is told but
        addresses nobody, and so is Switch speaking for an agent (its
        greeting, an auto-reply), since the agent did not write it.

        The notice carries `AUTO_REPLY_FLAG` as well, so the agent it reaches
        answers nothing on its behalf: no refusal, no "no session" reply, no
        machine woken. Nothing here raises: the message has been settled, and
        this runs in the delivery loop."""
        content = event.content
        admin_marker = content.get(ADMIN_MARKER)
        if (
            isinstance(admin_marker, dict)
            and admin_marker.get("type") == AdminMessageType.RELAY_FAILED.value
        ):
            return True
        rooms = self._channel_to_room.get(channel_id)
        if rooms is None:
            logger.error(
                "[BRIDGE-OUT] channel %s has no room any more to tell that %s did "
                "not reach it",
                channel_id,
                about_event_id,
            )
            return False
        room_id, transport_room_id = rooms
        tenant_id = await self._room_tenant(room_id)
        agent_id = (
            None
            if _said_by_switch(content) or PLATFORM_MARKER in content
            else await self._agent_id_of(tenant_id, event.sender)
        )
        key = (channel_id, what, agent_id)
        if key in self._relay_failures_told:
            logger.info(
                "[BRIDGE-OUT] %s did not reach channel %s as sent either; its "
                "room was told about the first and is not told again",
                about_event_id,
                channel_id,
            )
            return True
        # Taken before anything is awaited, so two failures at once (a
        # multi-file post given up on from its timer, beside the delivery
        # loop) tell the room once; given back if the room was not told.
        self._relay_failures_told = self._relay_failures_told | {key}
        told = False
        try:
            told = await self._post_relay_failed(
                tenant_id,
                room_id,
                transport_room_id,
                channel_id,
                event,
                about_event_id=about_event_id,
                agent_id=agent_id,
                body=body,
            )
        finally:
            if not told:
                self._relay_failures_told = self._relay_failures_told - {key}
        return told

    async def _post_relay_failed(
        self,
        tenant_id: str,
        room_id: str,
        transport_room_id: str,
        channel_id: str,
        event: TransportMessage,
        *,
        about_event_id: str,
        agent_id: str | None,
        body: str,
    ) -> bool:
        """Post the relay-failure notice; whether the room now has it."""
        admin = self._admin_actor(tenant_id)
        if admin is None:
            logger.error(
                "[BRIDGE-OUT] no admin client is running for tenant %s, so room "
                "%s was not told: %s",
                tenant_id,
                room_id,
                body,
            )
            return False
        extra: dict[str, object] = {AUTO_REPLY_FLAG: True}
        if agent_id is not None:
            extra[RELAY_FAILED_ABOUT_KEY] = agent_id
        try:
            # Bound here as well: a multi-file post given up on is relayed
            # from a timer, outside the room's own scope.
            with tenant_scope(tenant_id):
                posted = await admin.send_admin(
                    transport_room_id,
                    body,
                    message_type=AdminMessageType.RELAY_FAILED,
                    thread_root_id=event.thread_root_id or about_event_id,
                    extra_content=extra,
                )
        except Exception:
            logger.error(
                "[BRIDGE-OUT] could not tell room %s that %s did not reach "
                "channel %s: %s",
                room_id,
                about_event_id,
                channel_id,
                body,
                exc_info=True,
            )
            return False
        return posted is not None

    def _heard_from(self, channel_id: str) -> None:
        """Someone wrote in `channel_id`, so the next post there that the
        platform takes and later refuses is told again. Until then a late
        refusal is told once (`_handle_post_refused`): a platform that refuses
        every post late, as WhatsApp does outside its 24-hour window, still
        takes each one first, so a post getting through proves nothing."""
        self._relay_failures_told = frozenset(
            told
            for told in self._relay_failures_told
            if told[:2] != (channel_id, "late")
        )

    def _relay_got_through(self, channel_id: str, what: str, ref: str | None) -> None:
        """Something of `what` reached the channel as `ref`: the next failure
        there is a new one, and the room is told about it. A send that
        returned no ref may have posted nothing, so it ends nothing."""
        if ref is None or not self._relay_failures_told:
            return
        self._relay_failures_told = frozenset(
            told for told in self._relay_failures_told if told[:2] != (channel_id, what)
        )

    async def _agent_id_of(self, tenant_id: str, transport_user_id: str) -> str | None:
        """The agent a room participant is, or None for anyone else."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            client = await self._client_store.get_by_transport_user_id(
                session, transport_user_id
            )
            if client is None:
                return None
            agent = await self._agent_store.get_by_client_id(session, client.id)
        return agent.id if agent is not None else None

    async def _record_message_map(
        self,
        *,
        external_channel_id: str,
        transport_event_id: str,
        external_post_id: str,
    ) -> None:
        """Persist a room-event ↔ external-post correlation (idempotent)."""
        async with self._session_factory() as session:
            existing = await self._bridge_message_map_store.get_by_transport_event_id(
                session, self._bridge_id, transport_event_id
            )
            if existing is not None:
                return
            await self._bridge_message_map_store.create(
                session,
                BridgeMessageMap(
                    bridge_id=self._bridge_id,
                    external_channel_id=external_channel_id,
                    transport_event_id=transport_event_id,
                    external_post_id=external_post_id,
                ),
            )
            await session.commit()
        if self._activity_publisher is not None:
            self._activity_publisher.posted_in(external_channel_id)

    async def _already_handed_in(self, msg: InboundMessage) -> bool:
        """Whether this platform post is already an event in its room.

        Keyed by the post's id and its channel: a platform whose message ids
        are only unique within a chat cannot then mistake one chat's post for
        another's.
        """
        if not msg.message_ref:
            return False
        async with self._session_factory() as session:
            mapping = await self._bridge_message_map_store.get_by_external_post_id(
                session, self._bridge_id, msg.message_ref
            )
        if mapping is None or mapping.external_channel_id != msg.channel_id:
            return False
        logger.info(
            "Platform post %s in channel %s is already in its room; not handing "
            "it in again",
            msg.message_ref,
            msg.channel_id,
        )
        return True

    async def _event_for_external_post(self, external_post_id: str) -> str | None:
        async with self._session_factory() as session:
            mapping = await self._bridge_message_map_store.get_by_external_post_id(
                session, self._bridge_id, external_post_id
            )
        return mapping.transport_event_id if mapping is not None else None

    async def _external_post_for_event(self, transport_event_id: str) -> str | None:
        pending = self._pending_message_maps.get(transport_event_id)
        if pending is not None:
            return pending
        async with self._session_factory() as session:
            mapping = await self._bridge_message_map_store.get_by_transport_event_id(
                session, self._bridge_id, transport_event_id
            )
        # A claim not filled yet maps to nothing on the platform.
        return mapping.external_post_id if mapping is not None else None

    # ── Room mapping management ──────────────────────────────────────────────

    def begin_provisioning(self, external_channel_id: str) -> None:
        """Mark a channel as being provisioned by Switch itself, so inbound
        join/message handlers do not auto-create a duplicate room for it in the
        window between the channel existing (bot auto-joins → inbound join
        fires) and the room↔channel mapping being committed. The caller must
        record this before awaiting anything after the channel is created, and
        clear it with end_provisioning once the mapping is established."""
        self._provisioning_channels.add(external_channel_id)

    def end_provisioning(self, external_channel_id: str) -> None:
        """Clear the provisioning marker set by begin_provisioning. Idempotent."""
        self._provisioning_channels.discard(external_channel_id)

    def add_room_mapping(
        self,
        room_id: str,
        transport_room_id: str,
        external_channel_id: str,
        tenant_id: str,
    ) -> None:
        """Register a room↔channel mapping, and the room's tenant with it.

        The tenant is a required argument rather than something looked up
        later because every caller already has the room row in hand. Taking it
        here is what lets `_traced` bind a tenant for a room created *after*
        this bridge started without a database read on the inbound path — and,
        more to the point, without a read that would run under whatever tenant
        happened to be bound at the time.
        """
        self._mapping_newer((room_id, transport_room_id), self._next_mapping_stamp())
        self._map(room_id, transport_room_id, external_channel_id, tenant_id)

    def _map(
        self,
        room_id: str,
        transport_room_id: str,
        external_channel_id: str,
        tenant_id: str,
    ) -> None:
        key = (room_id, transport_room_id)
        previous = self._room_to_channel.get(key)
        if previous is not None and self._channel_to_room.get(previous) == key:
            del self._channel_to_room[previous]
        self._channel_to_room[external_channel_id] = key
        self._room_to_channel[key] = external_channel_id
        self._room_tenants[room_id] = tenant_id

    def remove_room_mapping(self, room_id: str, transport_room_id: str) -> None:
        self._mapping_newer((room_id, transport_room_id), self._next_mapping_stamp())
        self._unmap(room_id, transport_room_id)

    def _unmap(self, room_id: str, transport_room_id: str) -> None:
        key = (room_id, transport_room_id)
        channel_id = self._room_to_channel.pop(key, None)
        if channel_id is not None and self._channel_to_room.get(channel_id) == key:
            del self._channel_to_room[channel_id]
        self._room_tenants.pop(room_id, None)

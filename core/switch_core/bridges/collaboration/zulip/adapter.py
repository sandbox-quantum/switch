"""Zulip: one Generic bot in the organization's own Zulip, made by a member.

Switch hears the organization through one Zulip event queue (long polling, so
no public address is needed) and posts through the REST API as that one bot.

A channel (Zulip's "stream") is a room and each topic in it a thread, rooted
at the topic's first message. A message in "general chat", the channel's
topic-less top level, starts a conversation of its own, unless it quotes a
message there, which continues that one's conversation.

Every agent posts through the one bot with its name in bold at the head.
People are told apart by their Zulip user id: Zulip hides members' real email
addresses by default. A direct message to the bot is that person's chat with
their switch-buddy (`dm:<user id>`, channel type "lobby").

Turns are drawn in place where the organization lets anyone edit their own
messages at any time, and otherwise as reactions and replies, since an edit
refused after Zulip's edit window would never land (`edits_messages`). A card
that offers one choice out of a short list is also a poll, whose votes answer
it; typing the answer always works.

What only the process holding the bridge knows is kept in its stored state,
under the bot it was learned from: the event queue and how far through it
Switch is, the organization's edit settings and the turn mode they give, and
the open polls with the votes handled on each.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, ClassVar, Literal
from urllib.parse import quote, urljoin

import httpx
from sqlalchemy import exc as sa_exc

from switch_core.account_links import prompt_offer_value
from switch_core.bridges.collaboration.adapter import (
    ActivityMark,
    ActivityMarkRefused,
    AgentIdentity,
    ChannelNotBindable,
    MessagePartlySent,
    PlatformAdapter,
    PlatformRefused,
    PlatformThrottled,
    PrivateNoticeRefused,
    ProvisionedConfig,
    RefusalKind,
    RequestCard,
    RichContent,
    RichContentFailed,
    RichContentThrottled,
    RichContentWedged,
    TurnActivity,
)
from switch_core.bridges.collaboration.agent_icons import (
    MAX_AGENT_ICON_BYTES,
    fetch_agent_icon,
)
from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.cooldown import Cooldown
from switch_core.bridges.collaboration.inbound_files import read_capped, too_large
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    BridgeCredentialError,
    BridgeErrorKind,
    BridgeOperationError,
    ChannelMembers,
    ChannelNotUsable,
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
    InboundInteraction,
    InboundMessage,
    InboundUserJoin,
    InboundUserLeave,
    OutboundAttachment,
    PendingFile,
    PrivateNoticeDelivery,
    RetireOutcome,
    error_kind_for_status,
)
from switch_core.bridges.collaboration.session.renderers import (
    PICKS_ACTION,
    Markup,
    offered_controls,
    position_action,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    render_request,
    request_record,
    turn_status,
)
from switch_core.bridges.collaboration.zulip import client as zulip_client
from switch_core.bridges.collaboration.zulip import polls, setup
from switch_core.bridges.collaboration.zulip import text as ztext
from switch_core.bridges.collaboration.zulip.agent_bots import (
    AgentBot,
    AgentBotElsewhere,
    AgentBots,
    Roster,
    is_agent_bot_email,
)
from switch_core.bridges.collaboration.zulip.client import (
    DEFAULT_RETRY_AFTER,
    POLL_TIMEOUT,
    REACTION_AS_ASKED,
    WILDCARD_MENTION_REFUSED,
    AgentBotRefused,
    ZulipError,
    call,
    channel_gone,
    dead_bot,
    dead_bot_attention,
    new_topic_refused,
    queue_lost,
    throttled,
    transient,
    zulip_error_in,
)
from switch_core.bridges.collaboration.zulip.config import (
    MADE_BOT_ID,
    NEW_BOT_NAME,
    ZulipAccountCheck,
    ZulipConnectionConfig,
    ZulipServerInfo,
    ZulipSetupCheck,
    canonical_origin,
    turn_mode,
)
from switch_core.bridges.collaboration.zulip.text import (
    EDIT_CUT_MARKER,
    NEW_CONVERSATION_TOPIC,
)
from switch_core.outbound import (
    OutboundHostUnresolved,
    OutboundPolicy,
    OutboundURLRefused,
)
from switch_core.ui_spec import (
    UI_POSITION_PREFIX,
    CardProps,
    UISpec,
    button_action,
    card_buttons,
    card_link_buttons,
    to_text,
)

__all__ = [
    "EDIT_CUT_MARKER",
    "NEW_CONVERSATION_TOPIC",
    "ZulipAdapter",
    "ZulipConnectionConfig",
    "ZulipError",
    "ZulipServerInfo",
    "ZulipSetupCheck",
]

logger = logging.getLogger(__name__)

#: The events a queue is registered for.
EVENT_TYPES = (
    "message",
    "update_message",
    "delete_message",
    "reaction",
    "subscription",
    "stream",
    "submessage",
    "realm",
    "realm_user",
)
#: What a register returns with the queue: the organization's settings, its
#: people and bots, the bot's channels, the default channels' ids, and the
#: newest message id, which divides what catch-up reads from what the queue
#: delivers.
FETCH_EVENT_TYPES = (
    "realm",
    "realm_user",
    "subscription",
    "message",
    "default_streams",
)
#: The first feature level that lets a client ask for a longer-lived queue.
_IDLE_QUEUE_TIMEOUT_LEVEL = 481
_IDLE_QUEUE_TIMEOUT_SECONDS = 3600
# How long Zulip keeps a queue nobody polls, where it can't be asked for longer.
_DEFAULT_QUEUE_TIMEOUT_SECONDS = 600
# How many unread messages catch-up reads at a time.
_UNREAD_PAGE = 100
# Zulip's defaults; the server's own figures replace them once registered.
# An image as `to_text` writes it, which Zulip shows as a link it previews.
_CARD_IMAGE = re.compile(r"!\[([^\]]*)\]\((https://[^)\s]+)\)")
#: Said under a room-wide post Zulip would not let the bot notify everyone
#: with, in place of the mention.
WILDCARD_MENTION_NOTE = (
    "*Switch couldn't notify everyone here: Zulip lets only the roles an "
    "administrator chooses mention a whole channel of more than 15 people. "
    "An administrator can allow the bot under Organization permissions.*"
)
_DEFAULT_MESSAGE_LIMIT = 10_000
_DEFAULT_TOPIC_LIMIT = 60
# Room left in a message for the agent's name at its head, so a card or a
# turn drawn to `rich_fallback_limit` is still one message once it is named.
_LABEL_ROOM = 200
# How long a channel's settings are trusted before they are asked again.
_STREAM_TTL_SECONDS = 300.0
# Zulip's limits on a channel's name and description (`Stream`).
_CHANNEL_NAME_LIMIT = 60
_CHANNEL_DESCRIPTION_LIMIT = 1024

# The connection settings that name the agent bots owner.
_OWNER_KEYS = frozenset({"owner_email", "owner_api_key"})
# How long after the bot made a channel its subscription to it is taken for
# `create_channel`'s, wherever that ran: the bot makes channels nowhere else.
_SELF_MADE_SECONDS = 600.0
# How many times the id of a channel just made is asked for.
_CREATED_LOOKUP_TRIES = 3
# What each work mark is drawn as. Only the working mark is drawn
# (`supports_queue_reaction` is off): one reaction fewer per prompt.
_ACTIVITY_EMOJI: dict[ActivityMark, str] = {"working": "eyes", "queued": "hourglass"}
# How many of each remembered thing a process keeps: topic roots, where
# messages are, and the polls Switch posted.
_REMEMBERED = 2000
_POLLS_KEPT = 200
# How many settled polls are known as polls once their records are let go.
_SETTLED_POLLS_KEPT = 1000
# How many of a poll's votes are remembered one by one as handled, so a vote
# Zulip hands over again is not answered twice. Older ones are remembered as
# the newest id let go (`seen_through`), as Zulip numbers votes in order.
_VOTES_REMEMBERED = 200
# How many times a message that fails to relay is tried before it is marked
# read and given up on, so one that always fails can't be walked forever.
_RELAY_TRIES = 3
# How long reactions wait after a rate limit that didn't say how long.
_REACTIONS_RETRY_SECONDS = 30.0
# What Zulip answers an account that may not do what it asked, such as an
# owner the organization doesn't let make bots.
_INSUFFICIENT_PERMISSION = "Insufficient permission"
_GUEST_REFUSED = "Not allowed for guest users"
# How many numbered names a new topic tries before a random one.
_TOPIC_SUFFIXES = 5
_DM_PREFIX = "dm:"
# Why a message linking several uploads comes through without them.
_SEVERAL_UPLOADS = (
    "Switch can check only one file a message links with Zulip, so send each "
    "file in a message of its own"
)

KEY_NEEDED = (
    "Changing the bot's email needs the bot's API key too. Paste the bot's "
    "zuliprc again."
)

OWNER_KEY_NEEDED = (
    "Changing the agent bots owner needs that account's API key too. Paste "
    "its zuliprc again."
)

MADE_BOT_ON_EDIT = (
    "Switch records which bot it made for a connection; it can't be changed."
)

NEW_BOT_ON_EDIT = (
    "Switch makes a bot only when Zulip is connected. To use another bot, "
    "give its email and API key, or connect Zulip again as a new messaging app."
)

MOVE_REFUSED = (
    "The Zulip address of a connection can't be changed: Switch knows the "
    "people and channels it links by the numbers their organization gave "
    "them, and at another address the same numbers are other people and "
    "channels. To connect the organization at the new address, add it as a "
    "new messaging app."
)

GROUP_DM_POINTER = (
    "I don't take part in group direct messages. To talk to an agent, mention "
    "it in a channel Switch is in. To talk to your switch-buddy, write to me "
    "on my own."
)


class _HoldLost(Exception):
    """This process may no longer surely hold the bridge: stop handling what
    the queue delivered, and leave it for whoever holds it."""


class _StateNotSaved(Exception):
    """The bridge's stored state could not be saved; its cause says why."""


class ZulipReactionsRateLimited(RuntimeError):
    """Zulip is rate limiting the bot, so this reaction was not asked for.

    Not `ActivityMarkRefused`, which means refused for the life of the turn:
    a later attempt fixes this one, and the publisher tells the two apart by
    which one it catches."""


@dataclass(frozen=True)
class _Person:
    name: str
    is_bot: bool
    #: One of Zulip's own bots, such as Notification Bot.
    system: bool
    #: An agent's own bot (`agent_bots`), whose posts are Switch's.
    agent_bot: bool


@dataclass(frozen=True)
class _Stream:
    name: str
    private: bool
    archived: bool
    topics_policy: str


class _Recent[K, V]:
    """A mapping that forgets the least recently used entries past `size`."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._items: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K) -> V | None:
        if key not in self._items:
            return None
        self._items.move_to_end(key)
        return self._items[key]

    def put(self, key: K, value: V) -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._size:
            self._items.popitem(last=False)

    def drop(self, key: K) -> None:
        self._items.pop(key, None)

    def items(self) -> list[tuple[K, V]]:
        return list(self._items.items())

    def drop_value(self, value: V) -> None:
        for key in [k for k, v in self._items.items() if v == value]:
            del self._items[key]


class _PlainMarkup(Markup):
    """No marks at all, for a poll's question, which Zulip shows as written."""

    def bold(self, text: str) -> str:
        return text

    def code(self, text: str) -> str:
        return text

    def command(self, text: str) -> str:
        return text


_PLAIN = _PlainMarkup()


def _card_markdown(spec: UISpec, *, with_buttons: bool) -> str:
    """An agent's card as Zulip Markdown: images as links Zulip previews, and
    link buttons as links. Its buttons are listed only `with_buttons`, where
    no poll stands in for them."""
    text = _CARD_IMAGE.sub(
        lambda image: f"[{image.group(1) or 'image'}]({image.group(2)})",
        to_text(spec, with_buttons=with_buttons),
    )
    if with_buttons:
        return text
    links = [f"[{button.label}]({button.url})" for button in card_link_buttons(spec)]
    return "\n".join([text, *links]) if links else text


def _dm_user(channel_id: str) -> int | None:
    if not channel_id.startswith(_DM_PREFIX):
        return None
    user = channel_id.removeprefix(_DM_PREFIX)
    return int(user) if user.isdigit() else None


# How far down a chain of causes to look: exceptions raised from one another
# a few times, never this many on purpose.
_MAX_CAUSES = 32


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """`exc` and the causes it was raised from, outermost first, each once:
    an exception raised from itself ends the walk rather than looping."""
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen and len(seen) < _MAX_CAUSES:
        seen.add(id(link))
        yield link
        link = link.__cause__


def _bot_claim(config: ZulipConnectionConfig) -> str:
    return f"Zulip bot {config.bot_email.lower()} on {config.server_url}"


def _switch_unavailable(exc: BaseException) -> bool:
    """Whether Switch's own database was briefly out of reach or out of
    connections, or timed out, while a message was handed to it."""
    for link in _causes(exc):
        if isinstance(
            link,
            TimeoutError
            | sa_exc.TimeoutError
            | sa_exc.OperationalError
            | sa_exc.InterfaceError,
        ):
            return True
        if isinstance(link, sa_exc.DBAPIError) and link.connection_invalidated:
            return True
    return False


def _vote_handled(poll: dict[str, Any], submessage_id: int) -> bool:
    return submessage_id <= poll.get("seen_through", 0) or submessage_id in poll["seen"]


def _remember_vote(poll: dict[str, Any], submessage_id: int) -> None:
    seen = [*poll["seen"], submessage_id]
    let_go, poll["seen"] = seen[:-_VOTES_REMEMBERED], seen[-_VOTES_REMEMBERED:]
    if let_go:
        poll["seen_through"] = max(poll.get("seen_through", 0), *let_go)


#: How many owner accounts that made the agents' bots are remembered.
_OWNERS_KEPT = 10
#: How many agents whose bot a removal left active are named in what it says.
_LEFT_NAMED = 5
#: The deactivations of agents' bots going on after their connection's
#: removal (`ZulipAdapter.withdraw`), held so none is collected unfinished.
_RETIRING: set[asyncio.Task[str | None]] = set()


def _retry_after(exc: BaseException) -> float:
    """How long Zulip asked to wait before asking again, where it did."""
    found = zulip_error_in(exc)
    if found is None or not throttled(found):
        return 0.0
    return found.retry_after or DEFAULT_RETRY_AFTER


def _owner_cannot(exc: ZulipError) -> bool:
    """Whether Zulip refused the agent bots owner itself, for any agent:
    its key, a guest's, or a bot it may not make or change."""
    return dead_bot(exc) or exc.msg in (_INSUFFICIENT_PERMISSION, _GUEST_REFUSED)


def _press_of(poll: dict[str, Any], position: int) -> tuple[str, str, list[str]]:
    """What a vote for the poll's `position`th option presses, as the action,
    value and picks of an `InboundInteraction`: the prompt it answers, named
    by the numbers it offered (`offer`); the button the option stands for,
    by its own action and value (`presses`); a card's button by its position
    (`card_ref`); or a request card's choice."""
    offer = poll.get("offer")
    if isinstance(offer, list):
        return position_action(position), prompt_offer_value(offer), []
    presses = poll.get("presses")
    if isinstance(presses, list):
        action_id, value = presses[position - 1]
        return str(action_id), str(value), []
    if poll.get("card_ref") is not None:
        return f"{UI_POSITION_PREFIX}{position}", "", []
    return PICKS_ACTION, "", [str(position)]


def _expiry(expires_at: datetime | None) -> str | None:
    """When a notice's buttons stop working, which Zulip shows in each
    reader's own time."""
    if expires_at is None:
        return None
    return f"*Expires <time:{expires_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}>.*"


def _poster(speaker: AgentBot | None) -> dict[str, int]:
    """What a poll's record keeps of the agent's bot that posted it."""
    return {"by": speaker.user_id} if speaker is not None else {}


def _passing(exc: BaseException) -> bool:
    """A failure that may not happen again: Zulip's, a rate limit on a reply
    posted while the message was handled, or Switch's database."""
    return (
        transient(exc)
        or any(
            isinstance(link, PlatformThrottled | RichContentThrottled)
            for link in _causes(exc)
        )
        or _switch_unavailable(exc)
    )


class ZulipAdapter(PlatformAdapter):
    display_name: ClassVar[str] = "Zulip"
    channel_mention: ClassVar[str | None] = "@**all**"
    docs_slug: ClassVar[str | None] = "zulip"
    keeps_quiet_unless_listening: ClassVar[bool] = True
    persists_adapter_state: ClassVar[bool] = True
    shared_claim_is_a_fault: ClassVar[bool] = True
    withdraws_unstarted: ClassVar[bool] = True
    # A Generic bot cannot archive a channel, and its people keep its history.
    channel_on_delete: ClassVar[ChannelRetirement] = "left"
    supports_directory_search: ClassVar[bool] = True
    # Zulip links only web addresses, so a Console deeplink would arrive as text.
    renders_custom_url_schemes: ClassVar[bool] = False
    draws_session_activity: ClassVar[bool] = True
    # People read a channel's topics as one conversation.
    threads_share_context: ClassVar[bool] = True
    supports_activity_reactions: ClassVar[bool] = True
    supports_queue_reaction: ClassVar[bool] = False
    # A reply in a topic is in the channel too: a topic is all there is.
    broadcasts_thread_replies: ClassVar[bool] = True
    separate_attention_slot: ClassVar[bool] = True
    direct_chats_are_buddy_chats: ClassVar[bool] = True
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "direct_message"
    # The agents' bots are made and kept in line by the process holding the
    # bridge alone; a quiet copy learns them, to post as them.
    provisions_identities_when_quiet: ClassVar[bool] = False

    #: Seconds between attempts after Zulip could not be reached.
    retry_seconds: float = 5.0
    #: Seconds between attempts after Zulip said the bot can't act.
    dead_bot_retry_seconds: float = 60.0
    #: Seconds between checks of a Zulip too old to listen to.
    version_recheck_seconds: float = 600.0
    #: Seconds between a quiet copy's checks that the bot still works and its
    #: Zulip is one Switch listens to: it hears nothing, and `attention` says
    #: what it last found.
    quiet_check_seconds: float = 60.0
    #: Catch-up's share of Zulip's 200 calls a minute per bot: every call it
    #: makes, reading pages and relaying what they hold.
    catch_up_calls_per_minute: float = 100.0
    #: How far back catch-up relays; older unread is marked read and counted.
    #: Core keeps a message's receipt for as long, so nothing older can be
    #: told apart from a message already relayed.
    catch_up_days: float = 7.0
    #: How far back the bridge's first catch-up relays, before it has ever
    #: kept a place in an event queue: older unread is marked read.
    first_catch_up_hours: float = 24.0
    #: Seconds before unread messages whose relay failed are read again.
    relay_retry_seconds: float = 30.0
    #: Seconds between saves of the queue position while each poll brings new
    #: events. Once one brings none, the position is saved at once: until it
    #: is, Zulip answers every poll at once with the events already handled.
    position_save_seconds: float = 2.0
    #: Seconds one attached file may take to download.
    download_seconds: float = 60.0
    #: The longest rate-limit wait a send sits out itself, rather than handing
    #: the message back to be sent later.
    send_throttle_wait_seconds: float = 5.0
    #: Seconds between pointers to the same group DM, and to any group DM one
    #: person writes in, and between notes to one person about the same
    #: channel the bot isn't in.
    pointer_seconds: float = 600.0
    #: Seconds an agent posts through the Switch bot in a channel its own bot
    #: could not post in, before its bot is tried there again.
    speakerless_seconds: float = 600.0
    #: Seconds between looks at the direct messages people sent agents' bots,
    #: which nobody hears: each is answered with a pointer and marked read.
    agent_dm_seconds: float = 60.0
    #: The fewest seconds between looks for the agents' bots again where one
    #: is missing: a copy that doesn't hold the bridge learns of a bot the
    #: holder made only then, and a message for it can come first.
    relearn_seconds: float = 60.0
    #: Seconds between tries to make the agents' bots again while the agent
    #: bots owner can't, by the copy that holds the bridge.
    agent_bots_retry_seconds: float = 300.0
    #: Seconds a removal waits for the agents' bots to be deactivated before
    #: the rest goes on in the background (`withdraw`).
    withdraw_wait_seconds: float = 5.0

    def __init__(self, *, config: ZulipConnectionConfig) -> None:
        super().__init__()
        self._config = config
        self._http: httpx.AsyncClient | None = None
        # Reactions until the organization's edit settings say otherwise: an
        # edit Zulip refuses after its window would never land.
        self.edits_messages = False
        self._started = False
        self._listener: asyncio.Task[None] | None = None
        self._quiet_check: asyncio.Task[None] | None = None
        self._agent_dm_watch: asyncio.Task[None] | None = None
        self._bot_user_id: int | None = None
        self._bot_name = ""
        self._feature_level = 0
        self._identified = False
        self._version_pause: ZulipServerInfo | None = None
        self._dead: str | None = None
        self._message_limit = _DEFAULT_MESSAGE_LIMIT
        self._topic_limit = _DEFAULT_TOPIC_LIMIT
        self._realm_topics_policy = "allow_empty_topic"
        self._editing_allowed = True
        self._edit_limit_seconds: int | None = 600
        self._claim = _bot_claim(config)
        # The queue this process reads, once it is caught up, and the id of
        # the last event handled. Zulip is told only of events up to
        # `_acked_event_id`, the last saved: it lets go of what it is told,
        # and whoever holds the bridge next resumes from what was saved.
        self._queue_id: str | None = None
        self._last_event_id = -1
        self._acked_event_id = -1
        self._resume_stored = True
        # Whether a queue this process registered, or polled, may have held
        # events: once it is lost, what it held about channels is lined up
        # again.
        self._had_queue = False
        # One change to the agents' bots at a time: a sync that read the
        # agents before one was removed would otherwise bring its bot back.
        self._identities_lock = asyncio.Lock()
        # The queue and position in the stored state, and what it says of
        # messages whose relay failed (`_relay_state`).
        self._stored_position: tuple[str, int] | None = None
        self._stored_relay: tuple[dict[str, int], int | None] = ({}, None)
        # Never saved: monotonic time starts at boot, so 0.0 would throttle the
        # first save of a host up for less than `position_save_seconds`.
        self._position_saved_at = -math.inf
        self._save_lock = asyncio.Lock()
        # Polls Switch posted, by message id: where each is, its options and
        # question, whether it is settled, and the votes handled on it.
        self._poll_records: dict[str, dict[str, Any]] = {}
        # Settled polls whose records were let go, by message id: each has
        # said its outcome, and Zulip refuses to edit a poll.
        self._settled_polls: _Recent[str, bool] = _Recent(_SETTLED_POLLS_KEPT)
        # Polls a vote arrived on that are not Switch's, asked Zulip about once
        # (`_learned_prompt_poll`).
        self._foreign_polls: _Recent[str, bool] = _Recent(_REMEMBERED)
        # The person each link prompt this process sent went to, by its poll,
        # for the link to it (`direct_prompt_link`).
        self._prompt_people: _Recent[str, int] = _Recent(_REMEMBERED)
        self._next_catch_up_call = 0.0
        # The task catching up, whose every call to Zulip is paced.
        self._catching_up: asyncio.Task[Any] | None = None
        # Messages whose relay failed, by id: how many times.
        self._relay_failures: _Recent[int, int] = _Recent(_REMEMBERED)
        self._rewalk_at: float | None = None
        # Whether unread messages are being read again right now.
        self._walking = False
        self._newest_message_id = 0
        # Messages relayed but not yet marked read, tried again with the next.
        self._unmarked: list[int] = []
        self._people: dict[int, _Person] = {}
        self._people_loaded = False
        # People core knows on this bridge, by name (casefolded; None where
        # two share it) and by id: whom an agent's `@name` notifies.
        self._mentionable: dict[str, int | None] = {}
        # How each of those names is written, by the same key.
        self._spellings: dict[str, set[str]] = {}
        self._mentionable_ids: set[int] = set()
        self._mention_pattern: ztext.PeoplePattern | None = None
        self._subscribed: set[int] | None = None
        self._self_subscribed: set[int] = set()
        # The names (lowercased) of channels `create_channel` is making.
        self._creating: set[str] = set()
        self._streams: dict[int, tuple[_Stream, float]] = {}
        self._topic_roots: _Recent[tuple[int, str], int] = _Recent(_REMEMBERED)
        self._places: _Recent[int, tuple[int, str]] = _Recent(_REMEMBERED)
        self._last_edits: _Recent[str, int] = _Recent(_REMEMBERED)
        self._general_roots: _Recent[int, int] = _Recent(_REMEMBERED)
        self._channels_of: _Recent[int, str] = _Recent(_REMEMBERED)
        # The message a conversation started again at, in a channel its root
        # was moved into from another channel's room, by channel and root.
        self._restarted_roots: _Recent[tuple[str, int], int] = _Recent(_REMEMBERED)
        self._pointed_at: dict[str, float] = {}
        # Zulip meters the bot as a whole, and the publisher asks again on each
        # change of a turn, so without this every turn's retry meets the limit.
        self._reactions_cooldown = Cooldown(
            "Zulip", "reactions", "bot", "Marks on messages stop changing until then."
        )
        # The agents' own bots, where the connection names an owner to make
        # them with; None where every agent posts through the Switch bot.
        self._agent_bots: AgentBots | None = None
        # Why no agent posts through a bot of its own though an owner is set,
        # and the problem last said in the log, said again once it changes.
        self._agent_bots_problem: str | None = None
        self._agent_bots_reported: str | None = None
        # How many of the owner's agent bots belong to no agent here, as last
        # said in the log.
        self._leftover_bots = 0
        # The tenant's agents as last told, and when the agents' bots were
        # last looked for again for want of one (`_relearn_agent_bots`).
        self._known_agents: list[AgentIdentity] | None = None
        self._relearned_at: float | None = None
        self._learned_at: float | None = None
        # When to bring the agents' bots in line again, after a sync left an
        # agent without its bot: a person fixing it in Zulip tells Switch
        # nothing.
        self._agent_bots_retry_at: float | None = None
        # The agents whose bots this connection keeps, by agent id, kept in
        # the stored state: the bot of one that is gone is deactivated at the
        # next sync, whichever process saw it go.
        self._kept_agent_bots: set[str] = set()
        # The owner accounts this connection made the agents' bots with,
        # oldest first, kept in the stored state: an owner set later who is
        # an organization admin is given the earlier owners' bots.
        self._agent_bots_owners: list[int] = []
        # Whether the organization requires every account's name to be
        # unlike every other's, which a bot's name is checked against.
        self._unique_names = False
        # Cards and turns that can't be changed again, their author's bot
        # gone (`update_rich`).
        self._wedged: _Recent[str, bool] = _Recent(_REMEMBERED)
        # The icon each agent's bot was last given, by agent id: kept in the
        # stored state, so a restart uploads none again.
        self._agent_pictures: dict[str, str] = {}
        # Each agent's bot and the channels this process saw it into.
        self._bot_channels: set[tuple[int, int]] = set()
        # An agent's bot and a channel it could not post in, with when: its
        # agent posts through the Switch bot there for `speakerless_seconds`.
        self._speakerless: dict[tuple[int, int], float] = {}
        # Each agent's names (casefolded) and how they are written, with its
        # bot's user id: whom an agent's `@name` mentions.
        self._agent_mentions: dict[str, tuple[int, set[str]]] = {}
        # Who posted each message Switch sent lately: the user id of an
        # agent's bot, or the Switch bot's. Only its author edits a message.
        self._authors: _Recent[str, int] = _Recent(_REMEMBERED)

    # ── Setup and checks ─────────────────────────────────────────────────────

    @classmethod
    async def server_info(
        cls, server_url: str, *, outbound_policy: OutboundPolicy
    ) -> ZulipServerInfo:
        """What the Zulip at `server_url` says about itself, for the guided
        setup. Raises `BridgeCredentialError` with a sentence for the person."""
        return await setup.server_info(server_url, outbound_policy=outbound_policy)

    @classmethod
    async def check_setup(
        cls, connection_config: dict[str, object], *, outbound_policy: OutboundPolicy
    ) -> ZulipSetupCheck:
        """A bot's credentials, checked: the organization, the bot, its owner
        and the turn mode the organization's edit settings give."""
        return await setup.check_setup(
            connection_config, outbound_policy=outbound_policy
        )

    @classmethod
    async def check_account(
        cls,
        server_url: str,
        email: str,
        api_key: str,
        *,
        outbound_policy: OutboundPolicy,
    ) -> ZulipAccountCheck:
        """A person's account checked as one Switch can make the bot with,
        for the guided setup, and the turn mode the organization gives."""
        return await setup.check_account(
            server_url,
            email,
            api_key,
            outbound_policy=outbound_policy,
        )

    @classmethod
    async def provision(
        cls, connection_config: dict[str, object], *, outbound_policy: OutboundPolicy
    ) -> ProvisionedConfig:
        """The Switch bot, made with the person's own account where the
        connection names a bot to make rather than one made in Zulip."""
        return await setup.provisioned(
            connection_config, outbound_policy=outbound_policy
        )

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        """A supported Zulip at the organization's own address, a Generic bot
        there, and the agent bots owner where one is named, refused in the
        words the guided setup uses."""
        config = ZulipConnectionConfig.model_validate(connection_config)
        _, switch_bot = await setup.checked_bot(config, outbound_policy)
        await setup.checked_owner(config, outbound_policy, switch_bot)

    @classmethod
    def outbound_urls(cls, connection_config: dict[str, object]) -> list[str]:
        return [ZulipConnectionConfig.model_validate(connection_config).server_url]

    @classmethod
    def claimed_workspace(cls, connection_config: dict[str, object]) -> str | None:
        """The bot, not the organization: any member can make a bot, and two
        bridges on one bot would each relay every message."""
        return _bot_claim(ZulipConnectionConfig.model_validate(connection_config))

    @classmethod
    def edit_needs_credentials(
        cls, current: Mapping[str, object], changes: Mapping[str, object]
    ) -> str | None:
        """Why an edit (`changes`, as sent) of a connection's settings is
        refused as sent, or None. Asked before the edited settings are
        checked against Zulip, which sends the key, and whether the bridge is
        running or not, which `check_config_edit` is not.

        Another server (`_another_server`) is refused, key or no key: Zulip
        numbers users and channels per server, and numbers them afresh when
        an organization is exported and imported, so the bridge's account
        links and channel bindings would name other people and channels
        there. Another bot of the same organization needs the API key too,
        since the stored key is never sent for another bot, and another agent
        bots owner its own key, for the same reason. A bot to make
        (`NEW_BOT_NAME`) is refused, as Switch makes one only when a
        connection is registered, rather than stored and ignored. Which bot
        Switch made (`MADE_BOT_ID`) is Switch's to record: removing the
        connection deactivates it."""
        if NEW_BOT_NAME in changes:
            return NEW_BOT_ON_EDIT
        if MADE_BOT_ID in changes and changes[MADE_BOT_ID] != current.get(MADE_BOT_ID):
            return MADE_BOT_ON_EDIT
        if "server_url" in changes and _another_server(
            current.get("server_url"), changes["server_url"]
        ):
            return MOVE_REFUSED
        another_bot = "bot_email" in changes and _same(changes["bot_email"]) != _same(
            current.get("bot_email")
        )
        key = changes.get("api_key")
        if another_bot and not (isinstance(key, str) and key.strip()):
            return KEY_NEEDED
        another_owner = (
            "owner_email" in changes
            and changes["owner_email"] is not None
            and _same(changes["owner_email"]) != _same(current.get("owner_email"))
        )
        owner_key = changes.get("owner_api_key")
        if another_owner and not (isinstance(owner_key, str) and owner_key.strip()):
            return OWNER_KEY_NEEDED
        return None

    @classmethod
    def agent_bots_owner(cls, connection_config: Mapping[str, object]) -> str | None:
        owner = connection_config.get("owner_email")
        return owner if isinstance(owner, str) else None

    @classmethod
    def edit_needs_platform_check(
        cls, current: Mapping[str, object], edited: Mapping[str, object]
    ) -> bool:
        """False for an edit that only turns agent bots off: it sends Zulip
        nothing and needs nothing from it, and asking would refuse it while
        the Switch bot's key no longer works, the very time someone may want
        the bots off."""
        changed = {
            key for key in {*current, *edited} if current.get(key) != edited.get(key)
        }
        return not changed or not all(
            key in _OWNER_KEYS and edited.get(key) is None for key in changed
        )

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        found = zulip_error_in(exc)
        if found is not None:
            return "auth_failed" if dead_bot(found) else "platform_error"
        if isinstance(exc, httpx.TransportError):
            return "network"
        return None

    @classmethod
    def classify_error(cls, exc: BaseException) -> BridgeErrorKind | None:
        """Zulip's own refusals: a bot it no longer takes (`dead_bot`) is
        `auth`, a rate limit `rate_limited`, a channel out of the bot's reach
        `forbidden`; any other by its HTTP status. A refusal the adapter
        raised in Switch's terms (`PlatformThrottled`, `PlatformRefused`)
        carries Zulip's as its cause, which is read in its turn."""
        if not isinstance(exc, ZulipError):
            return None
        if throttled(exc):
            return "rate_limited"
        if dead_bot(exc):
            return "auth"
        if channel_gone(exc):
            return "forbidden"
        return error_kind_for_status(exc.status)

    @classmethod
    def classify_refusal(cls, exc: BaseException) -> RefusalKind:
        """A rate limit, an outage or a broken bot (which a person can fix
        without Switch) is tried again; a channel the bot may have lost a few
        times; anything else Zulip refuses, it will refuse again."""
        for link in _causes(exc):
            if isinstance(link, PlatformThrottled | RichContentThrottled):
                return "transient"
            if isinstance(link, PlatformRefused):
                return "permanent" if link.channel_reachable else "bounded"
            if isinstance(link, ZulipError):
                if transient(link) or dead_bot(link):
                    return "transient"
                if channel_gone(link):
                    return "bounded"
                return "permanent" if 400 <= link.status < 500 else "transient"
            if isinstance(link, httpx.HTTPError):
                return "transient"
        return "transient"

    @classmethod
    def refused_as_gone(cls, exc: BaseException) -> bool:
        return channel_gone(exc)

    async def confirm_gone(self, channel_id: str, exc: BaseException) -> bool:
        """Asked again: a channel gone, archived, or private and the bot no
        longer in it. A public channel the bot was taken out of still takes
        its posts, so that is reported by its event, not here. Only Zulip's
        own answer confirms it: any other failure to ask leaves it unconfirmed."""
        if _dm_user(channel_id) is not None:
            return False
        try:
            stream = await self._fetch_stream(int(channel_id))
            if stream.archived:
                return True
            if not stream.private:
                return False
            subscribed = await self._call(
                "GET",
                f"/api/v1/users/{self._bot_user_id}/subscriptions/{channel_id}",
            )
        except (ZulipError, httpx.HTTPError, OutboundURLRefused) as found:
            if isinstance(found, ZulipError) and channel_gone(found):
                # What Zulip answers a bot for a channel it can't see, as for
                # one that isn't there: "Invalid channel ID".
                return True
            logger.warning(
                "Could not ask Zulip whether channel %s is gone: %s",
                channel_id,
                found,
            )
            return False
        return not subscribed.get("is_subscribed", False)

    async def attention(self) -> str | None:
        """What is wrong with the bot or its Zulip, as last found: by the
        listener where this process holds the bridge, else by the quiet
        check. Asks Zulip nothing itself."""
        if self._version_pause is not None:
            return setup.version_paused(self._version_pause)
        return self._dead or self._agent_bots_problem

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def start(
        self,
        on_message: Callable[[InboundMessage], Awaitable[None]],
        on_command: Callable[[InboundCommand], Awaitable[None]],
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]],
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]],
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]],
    ) -> None:
        """Connect, and listen where this process holds the bridge.

        A bot Zulip refuses, or a Zulip out of reach, still starts: the
        refusal is the connection's attention, and the listener asks again.
        An older Zulip starts paused, with an attention saying so."""
        self._on_message = on_message
        self._on_command = on_command
        self._on_agent_joined = on_agent_joined
        self._on_user_joined = on_user_joined
        self._on_app_joined = on_app_joined
        self._restore_state()
        self._http = zulip_client.api_client(self._config, self.outbound_policy)
        try:
            await self._identify()
        except OutboundHostUnresolved as exc:
            # Unlike the outbound policy's other refusals, a name that does
            # not resolve may resolve in a moment.
            logger.warning("Zulip could not confirm the bot as it started: %s", exc)
        except (OutboundURLRefused, BridgeCredentialError):
            await self._http.aclose()
            raise
        except Exception as exc:
            if not (self._noticed(exc) or transient(exc)):
                await self._http.aclose()
                raise
            logger.warning("Zulip could not confirm the bot as it started: %s", exc)
        if self._config.owner_email and self._config.owner_api_key:
            self._agent_bots = AgentBots(
                owner=zulip_client.account_client(
                    self._config.server_url,
                    self._config.owner_email,
                    self._config.owner_api_key,
                    self.outbound_policy,
                ),
                make_client=self._account_client,
                unique_names=lambda: self._unique_names,
                earlier_owners=lambda: self._agent_bots_owners,
            )
        self._started = True
        if self._listening:
            self._start_listener()
        else:
            self._start_quiet_check()

    def set_listening(self, listening: bool) -> None:
        """Before `start` as the base has it, and after it too: the listener
        starts or stops with the change, and the quiet check the other way."""
        super().set_listening(listening)
        if not self._started:
            return
        if listening:
            self._start_listener()
        else:
            self._start_quiet_check()

    def _start_listener(self) -> None:
        if self._quiet_check is not None:
            self._quiet_check.cancel()
            self._quiet_check = None
        if self._listener is None or self._listener.done():
            self._listener = asyncio.create_task(self._listen())
        if self._agent_bots is not None and (
            self._agent_dm_watch is None or self._agent_dm_watch.done()
        ):
            self._agent_dm_watch = asyncio.create_task(self._watch_agent_dms())

    def _start_quiet_check(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            self._listener = None
        if self._agent_dm_watch is not None:
            self._agent_dm_watch.cancel()
            self._agent_dm_watch = None
        if self._quiet_check is None or self._quiet_check.done():
            self._quiet_check = asyncio.create_task(self._check_quietly())

    async def _check_quietly(self) -> None:
        """Ask Zulip every `quiet_check_seconds` whether the bot still works
        and its Zulip is one Switch listens to, for `attention`, in a process
        that does not hold the bridge and so hears nothing that would say."""
        while True:
            await asyncio.sleep(self.quiet_check_seconds)
            try:
                await self._identify()
            except Exception as exc:
                if not self._noticed(exc):
                    logger.warning("Zulip could not confirm the bot: %s", exc)

    async def _stop_tasks(self) -> None:
        for task in (self._listener, self._quiet_check, self._agent_dm_watch):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._listener = self._quiet_check = self._agent_dm_watch = None

    async def stop(self) -> None:
        self._started = False
        try:
            await self._stop_tasks()
            if self._http is not None and self._unmarked:
                await self._mark_read([])
            if self._relay_state() == self._stored_relay:
                await self._save_position(force=True)
            else:
                await self._save_state()
        except (_HoldLost, _StateNotSaved) as exc:
            logger.warning(
                "The Zulip queue position reached was not saved as the bridge "
                "stopped (%s), so whoever holds it next reads the queue again "
                "from the position saved before",
                exc.__cause__ or exc,
            )
        except Exception:
            logger.warning("The Zulip listener did not stop cleanly", exc_info=True)
        finally:
            if self._http is not None:
                await self._http.aclose()
            if self._agent_bots is not None:
                await self._agent_bots.close()
                self._agent_bots = None

    async def withdraw(self, others: Sequence[PlatformAdapter]) -> None:
        """Deactivate the bots this connection holds in Zulip, as it is
        removed: the Switch bot where Switch made it (`made_bot_id`), and each
        agent's bot, unless another connection to the same organization runs
        here and posts as them too. A bot someone made in Zulip is theirs and
        stays. Nothing listens from here on, so nothing asks Zulip with a bot
        that is going. On a copy that never started too
        (`withdraws_unstarted`): what the connection kept is then read from
        its stored state. Raises naming each bot left active.

        The Switch bot goes first: it is what hears the organization. The
        agents' bots may be hundreds, one call each, paced to the owner
        account's rate limit (`AgentBots.retire_all`), so they are
        deactivated through a client of their own. What is not done within
        `withdraw_wait_seconds` goes on in the background, and what that
        leaves active is logged as it ends."""
        self._started = False
        await self._stop_tasks()
        self._unmarked = []
        opened = self._http is None
        if opened:
            self._restore_state()
            self._http = zulip_client.api_client(self._config, self.outbound_policy)
        try:
            left = [
                bot
                for bot in (
                    await self._withdraw_switch_bot(),
                    await self._withdraw_agent_bots(others),
                )
                if bot is not None
            ]
        finally:
            if opened and self._http is not None:
                await self._http.aclose()
                self._http = None
        if left:
            raise BridgeOperationError(
                "Removing the Zulip connection left active: " + "; ".join(left)
            )

    async def _withdraw_agent_bots(
        self, others: Sequence[PlatformAdapter]
    ) -> str | None:
        """Deactivate the agents' bots this connection made, for `withdraw`;
        what was left active, or None, or None too where it goes on in the
        background."""
        agent_ids = set(self._kept_agent_bots)
        if self._agent_bots is not None:
            agent_ids |= {bot.agent_id for bot in self._agent_bots.known()}
        if not agent_ids:
            return None
        if any(
            isinstance(other, ZulipAdapter)
            and other._config.server_url == self._config.server_url
            for other in others
        ):
            logger.warning(
                "Another connection to Zulip at %s runs here, so the agents' "
                "bots it posts as are left active",
                self._config.server_url,
            )
            return (
                "the agents' bots, which another connection to this "
                "organization posts as"
            )
        if not (self._config.owner_email and self._config.owner_api_key):
            logger.warning(
                "The Zulip connection kept bots for %d agents, but no longer has "
                "the account that made them, so they are left active",
                len(agent_ids),
            )
            return (
                "the agents' bots, as the connection no longer has the account "
                "that made them"
            )
        retiring = asyncio.create_task(
            self._retire_agent_bots(
                self._config.owner_email, self._config.owner_api_key, agent_ids
            )
        )
        _RETIRING.add(retiring)
        retiring.add_done_callback(_RETIRING.discard)
        done, _ = await asyncio.wait({retiring}, timeout=self.withdraw_wait_seconds)
        if not done:
            logger.warning(
                "Deactivating the Zulip bots of %d agents goes on in the "
                "background, paced to Zulip's rate limit; what it leaves active "
                "is logged as it ends",
                len(agent_ids),
            )
            return None
        return retiring.result()

    async def _retire_agent_bots(
        self, owner_email: str, owner_api_key: str, agent_ids: set[str]
    ) -> str | None:
        """Deactivate the bots of `agent_ids` through a client of the owner
        account's own, which the adapter stopping doesn't close; what was
        left active, or None, said in the log either way."""
        bots = AgentBots(
            owner=self._account_client(owner_email, owner_api_key),
            make_client=self._account_client,
            unique_names=lambda: False,
            earlier_owners=lambda: (),
        )
        try:
            left = await bots.retire_all(agent_ids)
        except asyncio.CancelledError:
            logger.error(
                "Deactivating the Zulip bots of %d agents stopped before it "
                "finished, as the server shut down; those not done yet are "
                "left active",
                len(agent_ids),
            )
            raise
        except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
            logger.error(
                "Could not deactivate the Zulip bots of %d agents as their "
                "connection was removed, so they are left active: %s",
                len(agent_ids),
                exc,
            )
            return "the agents' bots"
        finally:
            await bots.close()
        if not left:
            return None
        logger.error(
            "Removing the Zulip connection left the bots of %d agents active: %s",
            len(left),
            ", ".join(left),
        )
        named = [f"the bot of agent {agent_id}" for agent_id in left[:_LEFT_NAMED]]
        if len(left) > _LEFT_NAMED:
            named.append(f"the bots of {len(left) - _LEFT_NAMED} more agents")
        return "; ".join(named)

    async def _withdraw_switch_bot(self) -> str | None:
        """Deactivate the Switch bot Switch made for this connection, through
        the account that made it; what was left active, or None. A connection
        since moved to another bot leaves the one made before as it is."""
        made = self._config.made_bot_id
        if made is None:
            return None
        bot = f"the Switch bot (Zulip user {made})"
        if not (self._config.owner_email and self._config.owner_api_key):
            logger.warning(
                "Switch made the Zulip bot %s, but the connection no longer has "
                "the account that made it, so the bot is left active",
                made,
            )
            return f"{bot}, as the connection no longer has the account that made it"
        unique = self._unique_names
        if not self._listening and self._http is not None:
            try:
                unique = await self._names_unique()
            except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
                logger.warning(
                    "Could not ask Zulip whether names must be unique, so the "
                    "Zulip bot %s keeps its name as it is deactivated: %s",
                    made,
                    exc,
                )
        async with self._account_client(
            self._config.owner_email, self._config.owner_api_key
        ) as owner:
            try:
                user = (await call(owner, "GET", f"/api/v1/users/{made}"))["user"]
                if str(user.get("email", "")).lower() != self._config.bot_email.lower():
                    logger.warning(
                        "The Zulip connection now connects another bot than the "
                        "bot %s Switch made for it, which is left as it is",
                        made,
                    )
                    return None
                if not user.get("is_active", True):
                    return None
                await setup.deactivate_bot(
                    owner,
                    made,
                    renamed_from=str(user["full_name"]) if unique else None,
                )
            except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
                logger.warning(
                    "Could not deactivate the Zulip bot %s Switch made for a "
                    "connection being removed: %s",
                    made,
                    exc,
                )
                return bot
        logger.info(
            "Deactivated the Zulip bot %s Switch made for a connection being removed",
            made,
        )
        return None

    def _account_client(self, email: str, api_key: str) -> httpx.AsyncClient:
        return zulip_client.account_client(
            self._config.server_url, email, api_key, self.outbound_policy
        )

    def _restore_state(self) -> None:
        """What the stored state says, when it was kept for this bot on this
        Zulip. Kept for another (the connection was edited to move it), it is
        dropped: its queue, polls and position belong to the other, and the
        bridge starts as if for the first time."""
        state = self.adapter_state
        if state.get("bot") != self._claim:
            if state:
                logger.warning(
                    "The Zulip bridge now connects %s; what it kept about the "
                    "bot it connected before is dropped, and it catches up as "
                    "on its first start",
                    self._claim,
                )
            return
        queue_id = state.get("queue_id")
        last_event_id = state.get("last_event_id")
        if isinstance(queue_id, str) and isinstance(last_event_id, int):
            self._stored_position = (queue_id, last_event_id)
        self.edits_messages = state.get("live_turns") is True
        editing_allowed = state.get("editing_allowed")
        if isinstance(editing_allowed, bool):
            self._editing_allowed = editing_allowed
        if "edit_limit_seconds" in state:
            limit = state["edit_limit_seconds"]
            self._edit_limit_seconds = limit if isinstance(limit, int) else None
        limits = state.get("limits")
        if isinstance(limits, dict):
            self._message_limit = int(limits.get("message", _DEFAULT_MESSAGE_LIMIT))
            self._topic_limit = int(limits.get("topic", _DEFAULT_TOPIC_LIMIT))
            self._realm_topics_policy = str(
                limits.get("topics_policy", "allow_empty_topic")
            )
        stored_polls = state.get("polls")
        if isinstance(stored_polls, dict):
            self._poll_records = {
                str(poll_id): {**record, "seen": list(record.get("seen", []))}
                for poll_id, record in stored_polls.items()
                if isinstance(record, dict)
            }
        settled_polls = state.get("settled_polls")
        if isinstance(settled_polls, list):
            for poll_id in settled_polls:
                self._settled_polls.put(str(poll_id), True)
        system_bots = state.get("system_bots")
        if isinstance(system_bots, dict):
            for user_id, name in system_bots.items():
                self._people[int(user_id)] = _Person(
                    name=str(name), is_bot=True, system=True, agent_bot=False
                )
        failures = state.get("relay_failures")
        if isinstance(failures, dict):
            for message_id, tries in failures.items():
                if isinstance(tries, int):
                    self._relay_failures.put(int(message_id), tries)
        rewalk_up_to = state.get("rewalk_up_to")
        if isinstance(rewalk_up_to, int):
            self._newest_message_id = rewalk_up_to
            self._rewalk_at = time.monotonic()
        pictures = state.get("agent_pictures")
        if isinstance(pictures, dict):
            self._agent_pictures = {
                str(agent_id): url
                for agent_id, url in pictures.items()
                if isinstance(url, str)
            }
        kept = state.get("agent_bots")
        if isinstance(kept, list):
            self._kept_agent_bots = {str(agent_id) for agent_id in kept}
        owners = state.get("agent_bots_owners")
        if isinstance(owners, list):
            self._agent_bots_owners = [
                owner for owner in owners if isinstance(owner, int)
            ]
        self._stored_relay = self._relay_state()

    def _snapshot(self) -> dict[str, object]:
        """The whole state to store, as it is now.

        With it go Zulip's own bots, which only a register names, and the
        messages whose relay failed, so a queue resumed elsewhere still skips
        the one and reads the others again, counting their tries."""
        failures, rewalk_up_to = self._relay_state()
        state: dict[str, object] = {
            "bot": self._claim,
            "live_turns": self.edits_messages,
            "editing_allowed": self._editing_allowed,
            "edit_limit_seconds": self._edit_limit_seconds,
            "limits": {
                "message": self._message_limit,
                "topic": self._topic_limit,
                "topics_policy": self._realm_topics_policy,
            },
            "polls": copy.deepcopy(self._poll_records),
            "settled_polls": [poll_id for poll_id, _ in self._settled_polls.items()],
            "system_bots": {
                str(user_id): person.name
                for user_id, person in self._people.items()
                if person.system
            },
            "relay_failures": failures,
            "agent_pictures": dict(self._agent_pictures),
            "agent_bots": sorted(self._kept_agent_bots),
            "agent_bots_owners": list(self._agent_bots_owners),
        }
        if rewalk_up_to is not None:
            state["rewalk_up_to"] = rewalk_up_to
        position = self._position()
        if position is not None:
            state["queue_id"], state["last_event_id"] = position
        return state

    def _relay_state(self) -> tuple[dict[str, int], int | None]:
        """The messages whose relay failed, with their tries, and the newest
        message to read unread ones again up to, while that is due or under
        way: a save made during a walk still says it is to be done."""
        failures = {
            str(message_id): tries for message_id, tries in self._relay_failures.items()
        }
        pending = self._rewalk_at is not None or self._walking
        return failures, self._newest_message_id if pending else None

    def _position(self) -> tuple[str, int] | None:
        """The queue and event to store: the queue being read once it is
        caught up, else the one stored before."""
        if self._queue_id is not None:
            return (self._queue_id, self._last_event_id)
        return self._stored_position

    async def _identify(self) -> None:
        """Who the bot is, and whether its Zulip is one Switch works with."""
        me = await self._call("GET", "/api/v1/users/me")
        settings = await self._call("GET", "/api/v1/server_settings")
        info = setup.info_from_settings(self._config.server_url, settings)
        self._bot_user_id = int(me["user_id"])
        self._bot_name = str(me["full_name"])
        self._feature_level = info.feature_level
        if info.supported:
            if self._version_pause is not None:
                logger.warning(
                    "Zulip at %s now runs %s; Switch listens to it again",
                    info.realm_url,
                    info.zulip_version,
                )
            self._version_pause = None
        else:
            if self._version_pause is None:
                logger.error(setup.version_paused(info))
            self._version_pause = info
        self._identified = True
        self._dead = None

    def _noticed(self, exc: BaseException) -> bool:
        """Keep what `exc` says is wrong with the bot as the attention; True
        when it said something. An agent's own bot refused says nothing of
        the Switch bot."""
        if isinstance(zulip_error_in(exc), AgentBotRefused):
            return False
        attention = dead_bot_attention(exc, self._config.server_url)
        if attention is None:
            return False
        if self._dead != attention:
            logger.error("The Zulip bot can't act: %s (%s)", attention, exc)
        self._dead = attention
        return True

    # ── Listening ────────────────────────────────────────────────────────────

    async def _listen(self) -> None:
        """Hear the organization through one event queue, kept across
        restarts and hand-overs, and made again only when Zulip drops it.

        A new queue is registered before anything is read, then whatever
        reached the bot before it (still unread for the bot) is caught up on;
        the queue holds everything after. A message is marked read once it is
        relayed, and the queue's position moves past an event only once it
        is dealt with, so a failure means reading it again, never losing it.
        Zulip is told only of the position last saved, so whoever resumes the
        queue from the stored state finds everything after it still there.
        A message whose relay failed is left unread and read again later, a
        few times at most. Nothing is handled once this process may no longer
        hold the bridge.
        """
        while True:
            try:
                await self._listen_once()
            except asyncio.CancelledError:
                raise
            except _HoldLost:
                await asyncio.sleep(self.retry_seconds)
            except Exception as exc:
                await self._after_failure(exc)

    async def _listen_once(self) -> None:
        if not self._identified:
            await self._identify()
        if self._version_pause is not None:
            await asyncio.sleep(self.version_recheck_seconds)
            await self._identify()
            return
        self._check_hold()
        if self._queue_id is None:
            await self._open_queue()
            return
        if self._rewalk_at is not None and time.monotonic() >= self._rewalk_at:
            await self._walk_unread_again()
            return
        answer = await self._poll(self._queue_id)
        if answer is None:
            return
        self._had_queue = True
        self._check_hold()
        events = [
            event
            for event in answer.get("events", [])
            if int(event["id"]) > self._last_event_id
        ]
        if events:
            await self._handle_events(events)
        elif self._last_event_id > self._acked_event_id:
            # Only events already handled came back, as they will until the
            # position past them is saved.
            await self._save_position(force=True)
        self._dead = None

    async def _poll(self, queue_id: str) -> dict[str, Any] | None:
        """One long poll of the queue, acknowledging what is saved; None
        when it was cut short because unread messages are due to be read
        again."""
        wait = (
            None
            if self._rewalk_at is None
            else max(0.0, self._rewalk_at - time.monotonic())
        )
        limit = asyncio.timeout(wait)
        try:
            async with limit:
                return await self._call(
                    "GET",
                    "/api/v1/events",
                    params={
                        "queue_id": queue_id,
                        "last_event_id": self._acked_event_id,
                    },
                    timeout=POLL_TIMEOUT,
                )
        except TimeoutError:
            if limit.expired():
                return None
            raise

    async def _walk_unread_again(self) -> None:
        """Read the unread messages again: the queue has moved past those
        whose relay failed. Saved once done, so whoever resumes the queue
        knows whether any are still to be read again, and how often each
        has failed. Cut short, even by a stop, they are still to be read
        again."""
        self._rewalk_at = None
        self._walking = True
        try:
            await self._mark_read([])
            await self._catch_up(
                self._newest_message_id,
                max_age_seconds=self.catch_up_days * 86400,
                first=False,
            )
        except BaseException:
            if self._rewalk_at is None:
                self._rewalk_at = time.monotonic() + self.relay_retry_seconds
            raise
        finally:
            self._walking = False
        await self._save_state()

    async def _after_failure(self, exc: BaseException) -> None:
        found = zulip_error_in(exc)
        if queue_lost(exc):
            logger.warning(
                "Zulip dropped the event queue, or let go of events past the "
                "position saved (%s); registering a new one and catching up on "
                "the messages it missed. Edits and deletions it held are lost",
                found,
            )
            self._queue_id = None
            return
        if isinstance(exc, _StateNotSaved) and not _passing(exc):
            logger.error(
                "%s; the Zulip queue is read again from the position saved "
                "before, and what it repeats is dropped as already handled",
                exc,
                exc_info=exc.__cause__,
            )
            await asyncio.sleep(self.retry_seconds)
        elif self._noticed(exc):
            await asyncio.sleep(self.dead_bot_retry_seconds)
        elif found is not None and throttled(found):
            logger.warning(
                "Zulip asked the listener to wait %.1fs for its rate limit",
                found.retry_after,
            )
            await asyncio.sleep(found.retry_after or DEFAULT_RETRY_AFTER)
        elif _passing(exc):
            logger.warning(
                "Zulip or Switch's database could not be reached, asking again: %s",
                exc,
            )
            await asyncio.sleep(self.retry_seconds)
        else:
            logger.error("The Zulip event queue failed, asking again", exc_info=exc)
            await asyncio.sleep(self.retry_seconds)

    def _check_hold(self) -> None:
        if not self.still_holds():
            raise _HoldLost("this process may no longer hold the bridge")

    async def _open_queue(self) -> None:
        """Resume the stored queue the first time, else register a new one
        and catch up on what reached the bot before it.

        Catch-up reaches back `catch_up_days`, or `first_catch_up_hours`
        where no queue was ever stored for this bot: on the bridge's first
        start, and until its first position is saved. A queue registered but
        not caught up is deleted, so a failure that repeats doesn't leave one
        behind on Zulip each time. One that replaces a queue lost while
        events may have been in it lines channels up again first."""
        stored = self._stored_position
        if self._resume_stored and stored is not None:
            await self._load_people()
            await self._load_subscriptions()
            self._resume_stored = False
            self._dead = None
            self._queue_id, self._last_event_id = stored
            self._acked_event_id = self._last_event_id
            return
        self._resume_stored = False
        data = {
            "event_types": json.dumps(list(EVENT_TYPES)),
            "fetch_event_types": json.dumps(list(FETCH_EVENT_TYPES)),
            "client_capabilities": json.dumps(setup.CLIENT_CAPABILITIES),
            "apply_markdown": "false",
        }
        if self._feature_level >= _IDLE_QUEUE_TIMEOUT_LEVEL:
            data["idle_queue_timeout"] = str(_IDLE_QUEUE_TIMEOUT_SECONDS)
        registered_at = time.monotonic()
        registered = await self._call("POST", "/api/v1/register", data=data)
        self._dead = None
        queue_id = str(registered["queue_id"])
        try:
            last_event_id = int(registered["last_event_id"])
            lost = self._subscribed if self._had_queue else None
            self._had_queue = True
            if lost is not None:
                await self._line_up_channels(lost, registered.get("subscriptions", []))
            self._learn_registered(registered)
            first = stored is None
            self._rewalk_at = None
            await self._catch_up(
                int(registered.get("max_message_id", 0)),
                max_age_seconds=(
                    self.first_catch_up_hours * 3600
                    if first
                    else self.catch_up_days * 86400
                ),
                first=first,
            )
            await self._replay_votes()
        except Exception:
            await self._delete_queue(queue_id)
            raise
        took = time.monotonic() - registered_at
        lifetime = int(
            registered.get("idle_queue_timeout_secs", _DEFAULT_QUEUE_TIMEOUT_SECONDS)
        )
        if took >= lifetime:
            logger.warning(
                "Zulip catch-up took %.0fs, longer than Zulip keeps a queue "
                "nobody polls (%ds): the queue is likely gone, and with it the "
                "edits and deletions made meanwhile",
                took,
                lifetime,
            )
        self._queue_id = queue_id
        self._last_event_id = last_event_id
        # Nothing in a new queue is acknowledged until its position is saved.
        self._acked_event_id = -1
        # Before the save: once a position is stored the bot has connected
        # before, so a first save that failed would otherwise skip them.
        if stored is None:
            await self._join_default_channels(registered)
        await self._save_position(force=True)

    async def _join_default_channels(self, registered: dict[str, Any]) -> None:
        """Join the organization's default channels, the ones Zulip puts every
        new member in, when the bot first connects. Each becomes a room as any
        channel the bot is added to does, its welcome offering the agents to
        invite. A private one, or one Zulip won't let the bot join, is left
        out, said in the log, and the connection works without it."""
        names: list[str] = []
        for stream_id in registered.get("realm_default_streams", []):
            if self._subscribed is not None and stream_id in self._subscribed:
                continue
            try:
                stream = (await self._call("GET", f"/api/v1/streams/{stream_id}"))[
                    "stream"
                ]
            except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
                logger.warning(
                    "Could not read Zulip default channel %s, so the Switch bot "
                    "doesn't join it: %s",
                    stream_id,
                    exc,
                )
                continue
            if stream.get("invite_only") or stream.get("is_archived"):
                logger.info(
                    "The Switch bot doesn't join Zulip default channel %s: it is "
                    "private or archived",
                    stream_id,
                )
                continue
            names.append(str(stream["name"]))
        if not names:
            return
        try:
            await self._call(
                "POST",
                "/api/v1/users/me/subscriptions",
                data={"subscriptions": json.dumps([{"name": name} for name in names])},
            )
        except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
            logger.warning(
                "Zulip didn't let the Switch bot join the organization's default "
                "channels (%s), so someone adds it to the channels they want: %s",
                ", ".join(names),
                exc,
            )
            return
        logger.info(
            "The Switch bot joined the organization's default channels: %s",
            ", ".join(names),
        )

    async def _line_up_channels(
        self, before: set[int], subscriptions: list[dict[str, Any]]
    ) -> None:
        """What a lost queue held about channels: those the bot was added to
        or taken out of, or that were archived, meanwhile are told as their
        events would have been, then the bridged channels' rooms are lined up
        with their people, as who joined or left went with the queue.

        A register names the archived channels the bot is still in too: they
        are not channels it was added to."""
        now: dict[int, dict[str, Any]] = {}
        archived: set[int] = set()
        for sub in subscriptions:
            if sub.get("is_archived"):
                archived.add(int(sub["stream_id"]))
            else:
                now[int(sub["stream_id"])] = sub
        added = [sub for stream_id, sub in now.items() if stream_id not in before]
        if added:
            await self._on_subscription({"op": "add", "subscriptions": added})
        gone = sorted(before - now.keys() - archived)
        if gone:
            await self._on_subscription(
                {"op": "remove", "subscriptions": [{"stream_id": s} for s in gone]}
            )
        for stream_id in sorted(before & archived):
            await self.report_channel_removed(str(stream_id), deleted=False)
        self._resync_members(
            sorted(
                channel_id
                for channel_id in self._bridged_channel_ids()
                if channel_id.isdigit() and int(channel_id) in now
            )
        )

    async def _delete_queue(self, queue_id: str) -> None:
        try:
            await self._call("DELETE", "/api/v1/events", params={"queue_id": queue_id})
        except Exception as exc:
            logger.warning(
                "Could not delete Zulip event queue %s, which Zulip lets go of "
                "once nobody polls it: %s",
                queue_id,
                exc,
            )

    def _learn_registered(self, registered: dict[str, Any]) -> None:
        self._message_limit = int(
            registered.get("max_message_length", _DEFAULT_MESSAGE_LIMIT)
        )
        self._topic_limit = int(
            registered.get("max_topic_length", _DEFAULT_TOPIC_LIMIT)
        )
        self._realm_topics_policy = str(
            registered.get("realm_topics_policy", "allow_empty_topic")
        )
        self._editing_allowed = bool(
            registered.get("realm_allow_message_editing", True)
        )
        limit = registered.get("realm_message_content_edit_limit_seconds")
        self._edit_limit_seconds = limit if isinstance(limit, int) else None
        self._unique_names = bool(registered.get("realm_require_unique_names", False))
        self._people.clear()
        for user in registered.get("realm_users", []):
            self._learn_person(user, system=False)
        for user in registered.get("cross_realm_bots", []):
            self._learn_person(user, system=True)
        self._people_loaded = True
        self._subscribed = {
            int(sub["stream_id"])
            for sub in registered.get("subscriptions", [])
            if not sub.get("is_archived")
        }
        self._apply_turn_mode()

    def _apply_turn_mode(self) -> None:
        live = (
            turn_mode(
                editing_allowed=self._editing_allowed,
                edit_limit_seconds=self._edit_limit_seconds,
            )
            == "live"
        )
        if live != self.edits_messages:
            logger.warning(
                "Zulip turns are now drawn %s: the organization %s",
                "in place" if live else "as reactions and replies",
                "lets anyone edit their messages at any time"
                if live
                else "limits editing",
            )
        self.edits_messages = live

    async def _load_people(self) -> None:
        answer = await self._call("GET", "/api/v1/users")
        for user in answer.get("members", []):
            self._learn_person(user, system=bool(user.get("is_system_bot")))
        self._people_loaded = True

    async def _load_subscriptions(self) -> None:
        answer = await self._call("GET", "/api/v1/users/me/subscriptions")
        self._subscribed = {
            int(sub["stream_id"])
            for sub in answer.get("subscriptions", [])
            if not sub.get("is_archived")
        }

    def _learn_person(self, user: dict[str, Any], *, system: bool) -> None:
        is_bot = bool(user.get("is_bot"))
        self._people[int(user["user_id"])] = _Person(
            name=str(user.get("full_name") or ""),
            is_bot=is_bot,
            system=system or bool(user.get("is_system_bot")),
            agent_bot=is_bot and is_agent_bot_email(str(user.get("email") or "")),
        )

    async def _person(self, user_id: int) -> _Person:
        known = self._people.get(user_id)
        if known is not None:
            return known
        answer = await self._call("GET", f"/api/v1/users/{user_id}")
        self._learn_person(answer["user"], system=False)
        return self._people[user_id]

    async def _pace(self) -> None:
        """Hold catch-up to its share of the bot's calls: each of its calls
        to Zulip waits here (`_call`)."""
        interval = 60.0 / self.catch_up_calls_per_minute
        now = time.monotonic()
        if self._next_catch_up_call > now:
            await asyncio.sleep(self._next_catch_up_call - now)
        self._next_catch_up_call = max(now, self._next_catch_up_call) + interval

    async def _catch_up(
        self, up_to: int, *, max_age_seconds: float, first: bool
    ) -> None:
        """Relay, oldest first, the bot's unread messages up to `up_to`, the
        newest message when the queue was registered (or the newest seen,
        reading again those whose relay failed); the queue delivers the rest.

        Older than `max_age_seconds` is marked read and counted, not relayed:
        on the bridge's `first` catch-up, it was written well before Switch
        was there. A failure that may not happen again is waited out and the
        same page or message asked for again, so the walk never starts over;
        one that fails for any other reason is left unread and walked past."""
        self._catching_up = asyncio.current_task()
        try:
            await self._catch_up_paced(up_to, max_age_seconds, first=first)
        finally:
            self._catching_up = None

    async def _catch_up_paced(
        self, up_to: int, max_age_seconds: float, *, first: bool
    ) -> None:
        anchor: str = "oldest"
        include_anchor = True
        cutoff = time.time() - max_age_seconds
        too_old = 0
        while True:
            self._check_hold()
            page = await self._persisting(
                lambda: self._unread_page(anchor, include_anchor)
            )
            messages = page.get("messages", [])
            done: list[int] = []
            for message in messages:
                message_id = int(message["id"])
                if message_id > up_to:
                    break
                if message_id in self._unmarked:
                    continue
                if int(message.get("timestamp", cutoff)) < cutoff:
                    too_old += 1
                    done.append(message_id)
                    continue
                self._check_hold()
                if await self._persisting(
                    partial(self._relay_one, message, message.get("flags", []))
                ):
                    done.append(message_id)
            await self._mark_read(done)
            if (
                len(messages) < _UNREAD_PAGE
                or not messages
                or int(messages[-1]["id"]) >= up_to
            ):
                break
            anchor = str(messages[-1]["id"])
            include_anchor = False
        if too_old and first:
            logger.warning(
                "Zulip bridge's first start: %d unread messages older than %g "
                "hours were marked read without being relayed",
                too_old,
                self.first_catch_up_hours,
            )
        elif too_old:
            logger.warning(
                "%d unread Zulip messages older than %g days were marked read "
                "without being relayed",
                too_old,
                max_age_seconds / 86400,
            )

    async def _unread_page(self, anchor: str, include_anchor: bool) -> dict[str, Any]:
        return await self._call(
            "GET",
            "/api/v1/messages",
            params={
                "anchor": anchor,
                "include_anchor": json.dumps(include_anchor),
                "num_before": "0",
                "num_after": str(_UNREAD_PAGE),
                "apply_markdown": "false",
                "allow_empty_topic_name": "true",
                "narrow": json.dumps([{"operator": "is", "operand": "unread"}]),
            },
        )

    async def _persisting[T](self, attempt: Callable[[], Awaitable[T]]) -> T:
        """`attempt`, tried again after each failure Zulip may not repeat,
        waiting as Zulip asks, for as long as this process holds the bridge."""
        while True:
            try:
                return await attempt()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                found = zulip_error_in(exc)
                if not _passing(exc) or queue_lost(exc):
                    raise
                wait = (
                    found.retry_after or DEFAULT_RETRY_AFTER
                    if found is not None and throttled(found)
                    else self.retry_seconds
                )
                logger.warning(
                    "Zulip catch-up waits %.1fs and asks again: %s", wait, exc
                )
                await asyncio.sleep(wait)
                self._check_hold()

    async def _handle_events(self, events: list[dict[str, Any]]) -> None:
        """Handle one poll's events in order, moving the queue's position
        past each only once it is dealt with. A failure worth trying again
        stops there, so the next poll asks for that event again."""
        relayed: list[int] = []
        try:
            for event in events:
                self._check_hold()
                if await self._handle_event(event):
                    relayed.append(int(event["message"]["id"]))
                self._last_event_id = max(self._last_event_id, int(event["id"]))
        except BaseException as failure:
            await self._mark_read(relayed)
            if isinstance(failure, Exception) and not isinstance(failure, _HoldLost):
                try:
                    await self._save_position(force=False)
                except Exception as unsaved:
                    logger.warning(
                        "Could not save the Zulip queue position reached before "
                        "an event failed: %s",
                        unsaved,
                    )
            raise
        await self._mark_read(relayed)
        await self._save_position(force=False)

    async def _handle_event(self, event: dict[str, Any]) -> bool:
        """Deal with one event: True for a message relayed, to be marked read.

        A failure Zulip may not repeat is raised; any other is logged and the
        event left behind, so one bad event does not hold up the rest."""
        kind = event.get("type")
        if kind == "message":
            return await self._relay_one(event["message"], event.get("flags", []))
        handlers: dict[str, Callable[[dict[str, Any]], Awaitable[None]]] = {
            "update_message": self._on_update_message,
            "delete_message": self._on_delete_message,
            "reaction": self._on_reaction_event,
            "subscription": self._on_subscription,
            "stream": self._on_stream,
            "submessage": self._on_submessage,
            "realm": self._on_realm,
            "realm_user": self._on_realm_user,
        }
        handler = handlers.get(str(kind))
        if handler is None:
            return False
        try:
            await handler(event)
        except Exception as exc:
            if _passing(exc) or isinstance(exc, _HoldLost):
                raise
            logger.exception("Could not handle a Zulip %s event", kind)
        return False

    async def _relay_one(self, message: dict[str, Any], flags: list[str]) -> bool:
        """Relay one message: True once it is dealt with and can be marked read.

        A failure that may not happen again is raised, for the caller to come
        back to the message. Any other is logged and the message left unread,
        to be read again after `relay_retry_seconds`; after `_RELAY_TRIES`
        it is marked read and given up on."""
        message_id = int(message["id"])
        self._newest_message_id = max(self._newest_message_id, message_id)
        try:
            await self._relay(message, flags)
        except Exception as exc:
            if _passing(exc) or isinstance(exc, _HoldLost):
                raise
            tries = (self._relay_failures.get(message_id) or 0) + 1
            if tries >= _RELAY_TRIES:
                self._relay_failures.drop(message_id)
                logger.error(
                    "Zulip message %s could not be relayed in %d tries; it is "
                    "marked read and won't reach Switch",
                    message_id,
                    tries,
                    exc_info=exc,
                )
                return True
            self._relay_failures.put(message_id, tries)
            if self._rewalk_at is None:
                self._rewalk_at = time.monotonic() + self.relay_retry_seconds
            logger.error(
                "Zulip message %s could not be relayed (try %d of %d); it is "
                "left unread and read again in %gs",
                message_id,
                tries,
                _RELAY_TRIES,
                self.relay_retry_seconds,
                exc_info=exc,
            )
            return False
        self._relay_failures.drop(message_id)
        return True

    async def _mark_read(self, message_ids: list[int]) -> None:
        """Mark relayed messages read, with any a failed mark left over.

        Never holds anything up: a mark Zulip could not take is tried again
        with the next, and one it refuses is marked one message at a time,
        dropping those it still refuses. A message deleted since is no
        refusal: Zulip marks what it has."""
        pending = list(dict.fromkeys([*self._unmarked, *message_ids]))
        self._unmarked = []
        if not pending:
            return
        try:
            await self._flag_read(pending)
            return
        except asyncio.CancelledError:
            self._unmarked = [*pending, *self._unmarked]
            raise
        except Exception as exc:
            if transient(exc) or dead_bot(exc):
                logger.warning(
                    "Zulip could not mark %d messages read; trying again with "
                    "the next: %s",
                    len(pending),
                    exc,
                )
                self._unmarked = pending
                return
            logger.warning(
                "Zulip refused to mark %d messages read, marking them one by one: %s",
                len(pending),
                exc,
            )
        for index, message_id in enumerate(pending):
            try:
                await self._flag_read([message_id])
            except asyncio.CancelledError:
                self._unmarked = [*pending[index:], *self._unmarked]
                raise
            except Exception as exc:
                if transient(exc):
                    self._unmarked.append(message_id)
                else:
                    logger.error(
                        "Zulip refused to mark message %s read; catch-up will "
                        "read it again: %s",
                        message_id,
                        exc,
                    )

    async def _flag_read(self, message_ids: list[int]) -> None:
        await self._call(
            "POST",
            "/api/v1/messages/flags",
            data={"messages": json.dumps(message_ids), "op": "add", "flag": "read"},
        )

    async def _save_position(self, *, force: bool) -> None:
        """Save the queue's position, at most every `position_save_seconds`
        unless `force`; raises as `_save_state` does."""
        if self._position() == self._stored_position:
            return
        if (
            not force
            and time.monotonic() - self._position_saved_at < self.position_save_seconds
        ):
            return
        await self._save_state()
        self._position_saved_at = time.monotonic()

    async def _save_state(self) -> None:
        """Store the whole state as it is now, while this process holds the
        bridge. One save at a time, each taking its snapshot once the one
        before is done, so the last stored is always the newest.

        Raises `_StateNotSaved` where the save failed, including where the
        bridge's lease is no longer this process's: the store checks that, so
        a save during a graceful stop still lands while the lease does. Until
        a position is saved the queue is read again from further back, and
        what it repeats is dropped as already seen."""
        async with self._save_lock:
            state = self._snapshot()
            position = self._position()
            relay = self._relay_state()
            try:
                await self.save_adapter_state(state)
            except Exception as exc:
                raise _StateNotSaved("Could not save the Zulip bridge's state") from exc
            self._stored_position = position
            self._stored_relay = relay
            if position is not None and position[0] == self._queue_id:
                self._acked_event_id = max(self._acked_event_id, position[1])

    # ── Relaying ─────────────────────────────────────────────────────────────

    async def _relay(self, message: dict[str, Any], flags: list[str]) -> None:
        if self._on_message is None:
            return
        sender_id = int(message["sender_id"])
        if sender_id == self._bot_user_id:
            return
        sender = self._people.get(sender_id)
        if sender is None:
            sender = await self._person(sender_id)
        if sender.system or sender.agent_bot:
            return
        message_id = int(message["id"])
        if message.get("type") != "stream":
            if not sender.is_bot:
                await self._relay_direct(message, sender_id)
            return
        stream_id = int(message["stream_id"])
        if self._subscribed is not None and stream_id not in self._subscribed:
            if not await self._joined_for_mention(message, stream_id, flags):
                return
        raw = str(message["content"])
        topic = str(message.get("subject", ""))
        channel_id = str(stream_id)
        root = await self._root_of(message_id, stream_id, topic, raw)
        if root != message_id and self._channels_of.get(root) not in (
            None,
            channel_id,
        ):
            # The root was relayed into another channel's room and has been
            # moved here since: the conversation starts again in this room,
            # and stays there however the topic is renamed or resolved.
            moved = (channel_id, root)
            root = self._restarted_roots.get(moved) or message_id
            self._restarted_roots.put(moved, root)
            if topic:
                self._topic_roots.put((stream_id, topic.lower()), root)
            else:
                self._general_roots.put(message_id, root)
        self._places.put(message_id, (stream_id, topic))
        self._channels_of.put(message_id, channel_id)
        stream = await self._stream(stream_id)
        channel_type: ChannelType = (
            "channel_private" if stream.private else "channel_public"
        )
        root_id = None if root == message_id else str(root)
        sender_name = str(message.get("sender_full_name") or sender.name)
        content = self.translate_inbound(raw)
        if content.strip().startswith("!") and self._on_command is not None:
            command, _, args = content.strip()[1:].partition(" ")
            await self._on_command(
                InboundCommand(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=str(sender_id),
                    sender_name=sender_name,
                    command=command,
                    args=args.strip(),
                    message_ref=str(message_id),
                    root_id=root_id,
                    channel_name=stream.name or None,
                )
            )
            return
        pending, failures = await self._uploads(message_id, raw)
        await self._on_message(
            InboundMessage(
                channel_id=channel_id,
                channel_type=channel_type,
                sender_id=str(sender_id),
                sender_name=sender_name,
                content=content,
                message_ref=str(message_id),
                root_id=root_id,
                channel_name=stream.name or None,
                pending_files=pending,
                attachment_failures=failures,
                self_mention_token=(
                    self._bot_name
                    if "mentioned" in flags and self._mentions_bot(raw)
                    else None
                ),
                sender_is_app=sender.is_bot,
            )
        )

    async def _relay_direct(self, message: dict[str, Any], sender_id: int) -> None:
        """A direct message: the sender's buddy chat when it is the two of
        them, and a pointer elsewhere when it is a group."""
        recipients = message.get("display_recipient")
        ids = (
            {int(r["id"]) for r in recipients if isinstance(r, dict)}
            if isinstance(recipients, list)
            else set()
        )
        others = ids - {sender_id, self._bot_user_id or -1}
        if others:
            await self._point_group(sender_id, sorted(ids - {self._bot_user_id or -1}))
            return
        if self._on_message is None:
            return
        message_id = int(message["id"])
        channel_id = f"{_DM_PREFIX}{sender_id}"
        self._channels_of.put(message_id, channel_id)
        sender_name = str(message.get("sender_full_name") or "")
        raw = str(message["content"])
        content = self.translate_inbound(raw)
        if content.strip().startswith("!") and self._on_command is not None:
            command, _, args = content.strip()[1:].partition(" ")
            await self._on_command(
                InboundCommand(
                    channel_id=channel_id,
                    channel_type="lobby",
                    sender_id=str(sender_id),
                    sender_name=sender_name,
                    command=command,
                    args=args.strip(),
                    message_ref=str(message_id),
                    channel_name=sender_name or None,
                )
            )
            return
        pending, failures = await self._uploads(message_id, raw)
        await self._on_message(
            InboundMessage(
                channel_id=channel_id,
                channel_type="lobby",
                sender_id=str(sender_id),
                sender_name=sender_name,
                content=content,
                message_ref=str(message_id),
                channel_name=sender_name or None,
                pending_files=pending,
                attachment_failures=failures,
            )
        )

    async def _post_paced(self, keys: tuple[str, ...], data: dict[str, str]) -> None:
        await self._post_paced_as(None, keys, data)

    async def _post_paced_as(
        self, speaker: AgentBot | None, keys: tuple[str, ...], data: dict[str, str]
    ) -> None:
        """Post `data` as `speaker`, or the Switch bot, unless something keyed
        by any of `keys` was said too recently to say again. A post that
        failed doesn't count, so the message's retry says it."""
        now = time.monotonic()
        self._pointed_at = {
            k: at
            for k, at in self._pointed_at.items()
            if now - at < self.pointer_seconds
        }
        if any(key in self._pointed_at for key in keys):
            return
        for key in keys:
            self._pointed_at[key] = now
        try:
            await self._post_message(data, speaker)
        except Exception:
            for key in keys:
                self._pointed_at.pop(key, None)
            raise

    async def _point_group(self, sender_id: int, user_ids: list[int]) -> None:
        """Point a group DM elsewhere, once in a while for each group and for
        each sender whatever the group: every pointer is a post of the bot's,
        which a person opening new groups must not be able to spend."""
        await self._post_paced(
            (f"group-sender:{sender_id}", "group:" + ",".join(map(str, user_ids))),
            {
                "type": "direct",
                "to": json.dumps(user_ids),
                "content": GROUP_DM_POINTER,
                "read_by_sender": "true",
            },
        )

    async def _joined_for_mention(
        self, message: dict[str, Any], stream_id: int, flags: list[str]
    ) -> bool:
        """A mention of the bot in a channel it isn't in. A linked member's
        mention in a public channel brings the bot in, and the message is
        relayed; anyone else is told by DM that the bot isn't there.

        Zulip hands a mentioned bot the message even in a private channel it
        isn't in, but won't describe that channel to it, so its name is read
        off the message."""
        if "mentioned" not in flags or not self._mentions_bot(str(message["content"])):
            return False
        sender_id = str(message["sender_id"])
        try:
            stream: _Stream | None = await self._stream(stream_id)
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                raise
            stream = None
        if (
            stream is not None
            and not stream.private
            and await self.is_linked_member(sender_id)
        ):
            await self._call(
                "POST",
                "/api/v1/users/me/subscriptions",
                data={
                    "subscriptions": json.dumps(
                        [{"name": await self._name_now(stream_id)}]
                    )
                },
            )
            self._self_subscribed.add(stream_id)
            if self._subscribed is not None:
                self._subscribed.add(stream_id)
            if self._on_app_joined is not None:
                try:
                    await self._on_app_joined(
                        InboundAppJoin(
                            channel_id=str(stream_id),
                            channel_type="channel_public",
                            channel_name=stream.name or None,
                            added_by_external_user_id=sender_id,
                        )
                    )
                except Exception as exc:
                    if _passing(exc):
                        self._self_subscribed.discard(stream_id)
                        if self._subscribed is not None:
                            self._subscribed.discard(stream_id)
                    raise
            return True
        name = stream.name if stream is not None else str(message["display_recipient"])
        await self._post_paced(
            (f"absent:{sender_id}:{stream_id}",),
            {
                "type": "direct",
                "to": json.dumps([int(sender_id)]),
                "content": (
                    "You mentioned me in "
                    f"{ztext.channel_link(name, self._config.server_url, stream_id)}"
                    ", but Switch isn't in "
                    "that channel, so it didn't see your message. Ask someone who "
                    "can to subscribe the Switch bot to the channel, then mention "
                    "me again."
                ),
                "read_by_sender": "true",
            },
        )
        return False

    async def _uploads(
        self, message_id: int, content: str
    ) -> tuple[list[PendingFile], list[AttachmentFailure]]:
        """The file a message attaches itself, once however often it links
        it, for the bridge to download once it admits the message
        (`download_inbound_file`). A link that is not a Zulip upload, one
        Zulip didn't attach or would not say whether it attached, or one of
        several uploads (`_attached_content`), is reported rather than dropped,
        so the room says what it is missing."""
        pending: list[PendingFile] = []
        failures: list[AttachmentFailure] = []
        seen: set[str] = set()
        for link in ztext.upload_links(content):
            if link.path in seen:
                continue
            seen.add(link.path)
            filename = link.name or link.path.rsplit("/", 1)[-1]
            if not ztext.UPLOAD_PATH.fullmatch(link.path):
                failures.append(
                    AttachmentFailure(
                        filename=filename, reason="its link is not a Zulip upload"
                    )
                )
                continue
            pending.append(
                PendingFile(
                    filename=filename,
                    mimetype="application/octet-stream",
                    size=None,
                    source=link.path,
                )
            )
        if not pending:
            return pending, failures
        if len(pending) > 1:
            failures.extend(
                AttachmentFailure(filename=file.filename, reason=_SEVERAL_UPLOADS)
                for file in pending
            )
            return [], failures
        try:
            current = await self._attached_content(message_id)
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                raise
            logger.warning(
                "Zulip would not say whether it attached the uploads message %s "
                "links, so it is relayed without them: %s",
                message_id,
                exc,
            )
            reason = "Switch couldn't ask Zulip whether the sender can open it"
        else:
            named = None if current is None else ztext.uploads_named(current)
            if named == {pending[0].source}:
                return pending, failures
            if named is None:
                reason = (
                    "Zulip didn't attach it to the message, which it does only "
                    "for a file the sender can open"
                )
            elif pending[0].source not in named:
                reason = "the message was edited and no longer links it"
            else:
                reason = _SEVERAL_UPLOADS
        failures.extend(
            AttachmentFailure(filename=file.filename, reason=reason) for file in pending
        )
        return [], failures

    async def _attached_content(self, message_id: int) -> str | None:
        """The message as it reads now, where Zulip attached any upload to it;
        None where it attached none. Zulip attaches only the uploads its
        sender can open, wherever the message names them (in a quote too),
        but says only whether it attached any: so it vouches for an upload
        only where the message, as Zulip judged it, names that one alone.
        Beside another, it would vouch for one the sender can't open, which
        the bot may."""
        answer = await self._call(
            "GET",
            "/api/v1/messages",
            params={
                "anchor": str(message_id),
                "num_before": "0",
                "num_after": "0",
                "apply_markdown": "false",
                "narrow": json.dumps(
                    [
                        {"operator": "id", "operand": message_id},
                        {"operator": "has", "operand": "attachment"},
                    ]
                ),
            },
        )
        messages = answer.get("messages") or []
        return str(messages[0]["content"]) if messages else None

    async def download_inbound_file(self, file: PendingFile) -> Attachment:
        """An upload a message linked (`_uploads`), through the temporary
        link Zulip grants the bot for it, read no further than the size limit
        and for no longer than `download_seconds`. The path was read out of
        the message, so it is checked again before the bot asks for it with
        its own credentials."""
        if not ztext.UPLOAD_PATH.fullmatch(file.source):
            raise ValueError(f"{file.source!r} is not the path of a Zulip upload")
        try:
            async with asyncio.timeout(self.download_seconds):
                grant = await self._call("GET", f"/api/v1/user_uploads/{file.source}")
                async with zulip_client.download_client(
                    self.outbound_policy
                ) as download:
                    data, mimetype = await self._download(
                        download, urljoin(self._config.server_url, str(grant["url"]))
                    )
        except TimeoutError as exc:
            raise TimeoutError(
                f"Zulip upload {file.filename} took over "
                f"{self.download_seconds:g}s to download"
            ) from exc
        return Attachment(filename=file.filename, mimetype=mimetype, data=data)

    async def _download(self, client: httpx.AsyncClient, url: str) -> tuple[bytes, str]:
        """A file's bytes and type, raising `FileTooLarge` once it outgrows
        what Switch relays. The link Zulip grants is temporary and needs no
        credentials, so none are sent with it, nor to wherever it redirects."""
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            declared = response.headers.get("content-length")
            if declared is not None and int(declared) > self._max_attachment_bytes:
                raise too_large(int(declared), self._max_attachment_bytes)
            data = await read_capped(response.aiter_bytes(), self._max_attachment_bytes)
            mimetype = response.headers.get("content-type", "application/octet-stream")
        return data, mimetype

    def _mentions_bot(self, content: str) -> bool:
        if f"|{self._bot_user_id}**" in content:
            return True
        own = self._bot_name.casefold()
        return any(name.casefold() == own for name in ztext.mentioned_names(content))

    # ── Events beyond messages ───────────────────────────────────────────────

    async def _on_update_message(self, event: dict[str, Any]) -> None:
        """An edit reaches the room the message was relayed into, unless
        Zulip only re-rendered the message (a link preview, a thumbnail).
        Where it was relayed is known while this process remembers it: for
        the last messages it relayed, saw moved into another channel, or
        found moved in Zulip's edit history (`_note_moved_in`). An edit of
        one moved into another channel before then, or long enough ago to be
        forgotten, goes to the room of the channel it is in now, which
        doesn't have it, and is dropped there. A topic moved or renamed is
        forgotten, so its root is read again; the thread stays with its
        root message."""
        if event.get("rendering_only"):
            return
        message_id = int(event["message_id"])
        stream_id = event.get("stream_id")
        if "orig_subject" in event or "new_stream_id" in event:
            moved_ids = [int(moved) for moved in event.get("message_ids", [message_id])]
            for moved in moved_ids:
                self._places.drop(moved)
            if "new_stream_id" in event and isinstance(stream_id, int):
                # Oldest last, so a long topic's root is the last forgotten.
                for moved in sorted(moved_ids, reverse=True):
                    if self._channels_of.get(moved) is None:
                        self._channels_of.put(moved, str(stream_id))
            if isinstance(stream_id, int):
                for topic in (event.get("orig_subject"), event.get("subject")):
                    if isinstance(topic, str):
                        self._topic_roots.drop((stream_id, topic.lower()))
        editor = event.get("user_id")
        if "content" not in event or editor == self._bot_user_id:
            return
        if isinstance(editor, int) and (await self._person(editor)).agent_bot:
            return
        channel_id = self._channels_of.get(message_id) or (
            str(stream_id) if isinstance(stream_id, int) else None
        )
        if channel_id is None:
            return
        await self.report_message_edited(
            channel_id, str(message_id), self.translate_inbound(str(event["content"]))
        )

    async def _on_delete_message(self, event: dict[str, Any]) -> None:
        """A deletion reaches the room the message was relayed into, where
        this process remembers it (`_on_update_message`), else the room of
        the channel it is in now."""
        ids = event.get("message_ids") or [event.get("message_id")]
        stream_id = event.get("stream_id")
        for raw in ids:
            if raw is None:
                continue
            message_id = int(raw)
            channel_id = self._channels_of.get(message_id) or (
                str(stream_id) if isinstance(stream_id, int) else None
            )
            self._places.drop(message_id)
            self._topic_roots.drop_value(message_id)
            self._restarted_roots.drop_value(message_id)
            if channel_id is not None:
                await self.report_message_deleted(channel_id, str(message_id))

    async def _on_reaction_event(self, event: dict[str, Any]) -> None:
        """A person's reaction, counted; the bot's and other bots' are not."""
        user_id = int(event["user_id"])
        if user_id == self._bot_user_id:
            return
        person = await self._person(user_id)
        if person.is_bot:
            return
        message_id = int(event["message_id"])
        channel_id = self._channels_of.get(message_id)
        if channel_id is None:
            return
        await self.report_reaction(
            channel_id,
            str(message_id),
            sender_id=str(user_id),
            reaction=str(event.get("emoji_name", "")),
            custom=event.get("reaction_type") != "unicode_emoji",
            added=event.get("op") == "add",
        )

    async def _on_subscription(self, event: dict[str, Any]) -> None:
        op = event.get("op")
        if op == "add":
            for sub in event.get("subscriptions", []):
                stream_id = int(sub["stream_id"])
                was_in = self._subscribed is not None and stream_id in self._subscribed
                if self._subscribed is not None:
                    self._subscribed.add(stream_id)
                if was_in or self._not_news(sub, stream_id):
                    continue
                if self._on_app_joined is None:
                    continue
                try:
                    await self._on_app_joined(
                        InboundAppJoin(
                            channel_id=str(stream_id),
                            channel_type="channel_private"
                            if sub.get("invite_only")
                            else "channel_public",
                            channel_name=str(sub.get("name") or "") or None,
                        )
                    )
                except Exception as exc:
                    if _passing(exc) and self._subscribed is not None:
                        self._subscribed.discard(stream_id)
                    raise
        elif op == "remove":
            for sub in event.get("subscriptions", []):
                stream_id = int(sub["stream_id"])
                self._self_subscribed.discard(stream_id)
                # Dropped only once reported, so lining channels up again
                # after a failed report still finds the channel gone.
                await self.report_channel_removed(str(stream_id), deleted=False)
                if self._subscribed is not None:
                    self._subscribed.discard(stream_id)
                await self._mark_stream_read(stream_id)
        elif op in ("peer_add", "peer_remove"):
            await self._on_peers(event, joined=op == "peer_add")

    def _not_news(self, sub: dict[str, Any], stream_id: int) -> bool:
        """Whether the bot's subscription to a channel is not core's to
        bridge: a channel `create_channel` made for a room, in this process
        or another, or an archived channel, where no room could post."""
        if stream_id in self._self_subscribed:
            return True
        if str(sub.get("name") or "").strip().lower() in self._creating:
            return True
        created = sub.get("date_created")
        if (
            self._bot_user_id is not None
            and sub.get("creator_id") == self._bot_user_id
            and isinstance(created, int)
            and time.time() - created < _SELF_MADE_SECONDS
        ):
            return True
        if sub.get("is_archived"):
            logger.warning(
                "The Switch bot was subscribed to archived Zulip channel %s, "
                "which is not bridged: no room could post there",
                stream_id,
            )
            return True
        return False

    async def _on_peers(self, event: dict[str, Any], *, joined: bool) -> None:
        streams = [int(s) for s in event.get("stream_ids", [])]
        if self._subscribed is not None:
            streams = [s for s in streams if s in self._subscribed]
        for raw in event.get("user_ids", []):
            user_id = int(raw)
            if user_id == self._bot_user_id:
                continue
            person = await self._person(user_id)
            if person.agent_bot and joined:
                await self._agent_bot_added(user_id, streams)
                continue
            if person.is_bot:
                continue
            for stream_id in streams:
                if joined:
                    if self._on_user_joined is None:
                        continue
                    stream = await self._stream(stream_id)
                    await self._on_user_joined(
                        InboundUserJoin(
                            channel_id=str(stream_id),
                            channel_type="channel_private"
                            if stream.private
                            else "channel_public",
                            external_user_id=str(user_id),
                            external_username=person.name,
                            channel_name=stream.name or None,
                        )
                    )
                else:
                    await self._user_left(
                        InboundUserLeave(
                            channel_id=str(stream_id),
                            external_user_id=str(user_id),
                            external_username=person.name or None,
                        )
                    )

    async def _agent_bot_added(self, user_id: int, streams: list[int]) -> None:
        """An agent's bot added to channels: Zulip doesn't say by whom, and
        anyone in a channel may add others to it unless an admin said
        otherwise, so the room judges it as an invite from someone it can't
        name (`adder_unknown`). Switch adding the bot itself arrives here
        too, for an agent already in the room. A bot of this connection's
        owner that Switch doesn't know as an agent's is left alone."""
        bot = (
            self._agent_bots.of_user(user_id) if self._agent_bots is not None else None
        )
        if bot is None or self._on_agent_joined is None:
            logger.info(
                "Zulip bot %s was added to channels %s, but it is no agent's "
                "bot this bridge knows",
                user_id,
                streams,
            )
            return
        for stream_id in streams:
            stream = await self._stream(stream_id)
            await self._on_agent_joined(
                InboundAgentJoin(
                    channel_id=str(stream_id),
                    channel_type="channel_private"
                    if stream.private
                    else "channel_public",
                    agent_name=bot.agent_name,
                    adder_unknown=True,
                    channel_name=stream.name or None,
                )
            )

    async def _mark_stream_read(self, stream_id: int) -> None:
        """Mark a channel the room let go of read, so catch-up doesn't bring
        its backlog back."""
        await self._call(
            "POST",
            "/api/v1/messages/flags/narrow",
            data={
                "anchor": "oldest",
                "num_before": "0",
                "num_after": "5000",
                "narrow": json.dumps(
                    [
                        {"operator": "channel", "operand": stream_id},
                        {"operator": "is", "operand": "unread"},
                    ]
                ),
                "op": "add",
                "flag": "read",
            },
        )

    async def _on_stream(self, event: dict[str, Any]) -> None:
        op = event.get("op")
        if op == "delete":
            for stream in event.get("streams", []):
                stream_id = int(stream["stream_id"])
                self._streams.pop(stream_id, None)
                await self.report_channel_removed(str(stream_id), deleted=False)
            return
        if op != "update":
            return
        stream_id = int(event["stream_id"])
        prop = event.get("property")
        value = event.get("value")
        self._streams.pop(stream_id, None)
        if prop == "is_archived" and value is True:
            await self.report_channel_removed(str(stream_id), deleted=False)
        elif prop == "name" and self._on_channel_named is not None:
            await self._on_channel_named(
                str(stream_id), str(event.get("name") or ""), str(value)
            )
        elif prop == "invite_only" and self._on_channel_type_learned is not None:
            await self._on_channel_type_learned(
                str(stream_id), "channel_private" if value else "channel_public"
            )

    async def _on_realm(self, event: dict[str, Any]) -> None:
        if event.get("op") == "update_dict":
            data = event.get("data", {})
        elif event.get("op") == "update":
            data = {str(event.get("property")): event.get("value")}
        else:
            return
        changed = False
        if "allow_message_editing" in data:
            self._editing_allowed = bool(data["allow_message_editing"])
            changed = True
        if "message_content_edit_limit_seconds" in data:
            limit = data["message_content_edit_limit_seconds"]
            self._edit_limit_seconds = limit if isinstance(limit, int) else None
            changed = True
        if "topics_policy" in data:
            self._realm_topics_policy = str(data["topics_policy"])
            changed = True
        if "require_unique_names" in data:
            self._unique_names = bool(data["require_unique_names"])
        if changed:
            self._apply_turn_mode()
            await self._save_state()

    async def _on_realm_user(self, event: dict[str, Any]) -> None:
        person = event.get("person", {})
        if not isinstance(person, dict) or "user_id" not in person:
            return
        user_id = int(person["user_id"])
        op = event.get("op")
        if op == "add":
            self._learn_person(person, system=False)
        elif op == "update":
            if user_id == self._bot_user_id and "full_name" in person:
                self._bot_name = str(person["full_name"])
            known = self._people.get(user_id)
            if known is not None and "full_name" in person:
                self._people[user_id] = _Person(
                    name=str(person["full_name"]),
                    is_bot=known.is_bot,
                    system=known.system,
                    agent_bot=known.agent_bot,
                )

    # ── Polls ────────────────────────────────────────────────────────────────

    async def _remember_poll(
        self, poll_id: str, record: dict[str, Any], handle: str
    ) -> None:
        self._poll_records[poll_id] = record
        while len(self._poll_records) > _POLLS_KEPT:
            oldest = next(
                (
                    kept
                    for kept, poll in self._poll_records.items()
                    if poll.get("settled")
                ),
                next(iter(self._poll_records)),
            )
            if self._poll_records[oldest].get("settled"):
                self._settled_polls.put(oldest, True)
            else:
                logger.warning(
                    "Switch keeps at most %d open Zulip polls, so it forgets poll "
                    "%s, the oldest: votes on it no longer answer its card, though "
                    "typing the answer still does",
                    _POLLS_KEPT,
                    oldest,
                )
            del self._poll_records[oldest]
        try:
            await self._save_state()
        except (_HoldLost, _StateNotSaved) as exc:
            logger.warning(
                "Zulip poll %s for request %s could not be saved (this process "
                "may no longer hold the bridge): once another process listens, "
                "votes on it won't answer the card, though typing the answer "
                "still will",
                poll_id,
                handle,
                exc_info=exc.__cause__,
            )

    async def _on_submessage(self, event: dict[str, Any]) -> None:
        await self._vote(event, int(event["message_id"]))

    async def _learned_prompt_poll(self, message_id: int) -> dict[str, Any] | None:
        """The record of the link prompt's poll a vote is on, learned from
        Zulip when the first vote on it arrives, or None for any other poll: a
        person's own, or one of Switch's it let go of.

        Any process may send a prompt (`send_direct_prompt`), and only this
        one hears its votes, so the poll is read back from Zulip: a direct
        message from the Switch bot to one person, asking `PROMPT_QUESTION`.
        Nobody else can post as the bot. Each poll is asked about once, and a
        failure Zulip may not repeat is raised to be handled again."""
        key = str(message_id)
        if self._foreign_polls.get(key) or self._settled_polls.get(key):
            return None
        try:
            answer = await self._call(
                "GET",
                f"/api/v1/messages/{message_id}",
                params={"apply_markdown": "false", "allow_empty_topic_name": "true"},
            )
        except (ZulipError, httpx.HTTPError) as exc:
            if _passing(exc):
                raise
            self._foreign_polls.put(key, True)
            return None
        message = answer.get("message")
        offer = (
            polls.prompt_offer(str(message.get("content", "")))
            if isinstance(message, dict)
            and message.get("sender_id") == self._bot_user_id
            and message.get("type") == "private"
            else None
        )
        people = (
            [
                int(person["id"])
                for person in message.get("display_recipient", [])
                if isinstance(person, dict) and person.get("id") != self._bot_user_id
            ]
            if offer is not None and isinstance(message, dict)
            else []
        )
        if offer is None or len(people) != 1:
            self._foreign_polls.put(key, True)
            return None
        numbers, options = offer
        record: dict[str, Any] = {
            "channel": f"{_DM_PREFIX}{people[0]}",
            "thread": None,
            "options": options,
            "question": polls.PROMPT_QUESTION,
            "settled": False,
            "seen": [],
            "offer": numbers,
        }
        await self._remember_poll(key, record, "a link prompt")
        return record

    async def _vote(self, submessage: dict[str, Any], message_id: int) -> None:
        """A vote on one of the poll's own options, pressed as that option
        (the token-less shape: the card is found by the poll's id).

        Each vote is pressed at most once, whatever order votes arrive in and
        whoever holds the bridge: the votes handled on a poll are kept with
        it, and a vote is stored as handled before it is pressed, as Switch
        would answer a vote pressed again as a second answer. A stop that
        cuts a press off leaves it pressed once or not at all, and says so.
        A vote whose failure Zulip or Switch's database may not repeat is
        taken back and raised, to be handled again; one that fails for any
        other reason, reading it included, is logged and counted as handled,
        so it can't fail again on every queue Switch registers."""
        submessage_id = int(submessage.get("submessage_id", submessage.get("id", 0)))
        poll = self._poll_records.get(str(message_id))
        if poll is None:
            poll = await self._learned_prompt_poll(message_id)
        if poll is None or _vote_handled(poll, submessage_id):
            return
        sender_id = int(submessage["sender_id"])
        if sender_id == self._bot_user_id:
            return
        try:
            vote = polls.vote_in(
                {**submessage, "submessage_id": submessage_id}, int(poll["options"])
            )
            if vote is None:
                return
            voter = await self._person(sender_id)
        except Exception as exc:
            if _passing(exc) or isinstance(exc, _HoldLost):
                raise
            logger.exception(
                "Could not read vote %d on Zulip poll %d; it is not read again",
                submessage_id,
                message_id,
            )
            _remember_vote(poll, submessage_id)
            await self._save_state()
            return
        if voter.is_bot or self._on_interaction is None:
            return
        handled = (poll["seen"], poll.get("seen_through", 0))
        _remember_vote(poll, submessage_id)
        try:
            await self._save_state()
        except BaseException:
            poll["seen"], poll["seen_through"] = handled
            raise
        try:
            card_ref = poll.get("card_ref")
            action_id, value, picked = _press_of(poll, vote.position)
            await self._on_interaction(
                InboundInteraction(
                    channel_id=str(poll["channel"]),
                    sender_id=str(sender_id),
                    sender_name=voter.name,
                    sender_display_name=voter.name,
                    action_id=action_id,
                    value=value,
                    picked=picked,
                    message_ref=str(card_ref or message_id),
                    thread_ref=str(poll.get("thread") or message_id),
                    interaction_id=str(submessage_id),
                )
            )
        except asyncio.CancelledError:
            logger.warning(
                "Zulip stopped listening while vote %d on poll %d was being "
                "answered: it counts as answered, so if Switch had not taken it "
                "yet it answers nothing, though typing the answer still does",
                submessage_id,
                message_id,
            )
            raise
        except Exception as exc:
            if not (_passing(exc) or isinstance(exc, _HoldLost)):
                logger.exception(
                    "Could not answer vote %d on Zulip poll %d; it is not tried again",
                    submessage_id,
                    message_id,
                )
                return
            poll["seen"], poll["seen_through"] = handled
            try:
                await self._save_state()
            except (_HoldLost, _StateNotSaved) as unsaved:
                logger.warning(
                    "Vote %d on Zulip poll %d is to be answered again, but that "
                    "could not be saved: once another process listens it reads "
                    "as answered, and only typing the answer still answers it",
                    submessage_id,
                    message_id,
                    exc_info=unsaved.__cause__,
                )
            raise

    async def _replay_votes(self) -> None:
        """Votes cast on open polls while no queue was open: they are no
        unread message, so catch-up alone would miss them. Replayed in the
        order they were cast, skipping those already handled.

        Every open poll is read in one call, held to catch-up's share of the
        bot's calls, and a failure Zulip may not repeat is waited out there,
        so a rate limit can't throw the new queue away and start over. A poll
        Zulip no longer gives back, deleted or older than the history the
        organization's plan shows, is forgotten. Leaving its channel is no
        reason: Zulip gives the bot its own messages there still."""
        open_polls = [
            poll_id
            for poll_id, poll in self._poll_records.items()
            if not poll.get("settled")
        ]
        if not open_polls:
            return
        try:
            answer = await self._persisting(partial(self._read_polls, open_polls))
        except ZulipError as exc:
            logger.warning(
                "Could not read the votes on %d open Zulip polls, so votes cast "
                "while no queue was open are not answered: %s",
                len(open_polls),
                exc,
            )
            return
        found = {str(message["id"]): message for message in answer["messages"]}
        gone = [poll_id for poll_id in open_polls if poll_id not in found]
        if gone:
            logger.warning(
                "Zulip no longer gives back polls %s (deleted, or older than the "
                "history the organization's plan shows), so Switch forgets them",
                ", ".join(gone),
            )
            for poll_id in gone:
                self._poll_records.pop(poll_id, None)
            await self._save_state()
        seen: list[tuple[int, int, dict[str, Any]]] = []
        for poll_id, message in found.items():
            poll = self._poll_records.get(poll_id)
            if poll is None:
                continue
            for sub in message.get("submessages", []):
                sub_id = int(sub.get("id", sub.get("submessage_id", 0)))
                if not _vote_handled(poll, sub_id):
                    seen.append((sub_id, int(poll_id), sub))
        for sub_id, voted_on, sub in sorted(seen, key=lambda found: found[0]):
            self._check_hold()
            await self._vote({**sub, "submessage_id": sub_id}, voted_on)

    async def _read_polls(self, poll_ids: list[str]) -> dict[str, Any]:
        await self._pace()
        return await self._call(
            "GET",
            "/api/v1/messages",
            params={
                "message_ids": json.dumps([int(poll_id) for poll_id in poll_ids]),
                "apply_markdown": "false",
                "allow_empty_topic_name": "true",
            },
        )

    def _poll_text(self, text: str) -> str:
        """A poll's question or option with every mention in it, of anyone
        but the bot, shown as written without notifying anyone. Zulip
        notifies for mentions anywhere in a poll's message, its options
        included, but its poll shows them as plain text: a person Switch
        would mention in a post (`_render_outbound`) would read as markup."""
        return self.defuse_mass_mentions(self._defused(text, lambda _: False))

    def _pollable(self, card: RequestCard) -> tuple[str, list[str]] | None:
        """The card's detail and its poll's options, or None where the card
        stays text: no single choice to make, labels a poll would change, or
        a form too long to answer from. The detail leads with whoever the
        card asks, as `rich_fallback_text` draws it."""
        if card.unavailable_reason:
            return None
        controls = offered_controls(card.request)
        labels = polls.poll_labels(controls)
        if labels is None:
            return None
        lead = self._notify_lead(card)
        drawn = render_request(
            card.request,
            card.reference,
            escape=self._rich_escape,
            limit=max(1, self.rich_fallback_limit() - len(lead)),
            markup=self.rich_markup(),
            responder=None,
            unavailable_reason=None,
            control_label_limit=None,
            tick_menu=False,
        )
        if not drawn.answerable:
            return None
        return lead + drawn.text, [self._poll_text(label) for label in labels]

    async def _post_poll_card(
        self,
        channel_id: str,
        agent_name: str,
        card: RequestCard,
        thread_root_id: str | None,
        detail: str,
        labels: list[str],
    ) -> str:
        """The card's detail, then its poll in the same place. The poll is the
        card's post. A poll Zulip refuses leaves the detail as the card."""
        detail_ref = await self._rich_send(
            channel_id, agent_name, detail, thread_root_id
        )
        thread = thread_root_id or detail_ref
        try:
            speaker = await self._author_of(detail_ref)
            question = self._poll_text(
                polls.poll_question(
                    await self._poll_label(agent_name, speaker),
                    polls.question_of(card.request),
                    self._known_name,
                )
            )
            topic = await self._topic_for(channel_id, detail_ref, "")
            sent = await self._post_to(
                channel_id, topic, polls.poll_content(question, labels), speaker
            )
        except Exception as exc:
            logger.error(
                "Zulip would not take the poll for request %s in channel %s, so "
                "the card stays text: %s",
                card.reference.handle,
                channel_id,
                exc,
            )
            return detail_ref
        poll_ref = str(sent["id"])
        self._after_post(channel_id, topic, int(poll_ref), thread)
        await self._remember_poll(
            poll_ref,
            {
                "channel": channel_id,
                "thread": thread,
                "options": len(labels),
                "question": question,
                "settled": False,
                "seen": [],
                **_poster(speaker),
            },
            card.reference.handle,
        )
        return poll_ref

    async def _settle_poll(
        self, poll_ref: str, poll: dict[str, Any], card: RequestCard
    ) -> None:
        """Retitle the poll with what became of the card: its author may at
        any age, so this works whichever way turns are drawn. Built from the
        question the poll was posted with, so asking again is harmless."""
        responder = card.responder_external_id
        outcome = request_record(
            card.request,
            card.reference,
            escape=lambda label: label,
            limit=polls.QUESTION_LIMIT,
            markup=_PLAIN,
            responder=self._person_name(responder) if responder else None,
        )
        question = polls.settled_question(poll["question"], outcome)
        await self._call_as(
            await self._poll_poster(poll),
            "POST",
            "/api/v1/submessage",
            data=polls.retitle(poll_ref, question),
        )

    async def _poll_settled(self, poll_ref: str) -> None:
        poll = self._poll_records.get(poll_ref)
        if poll is not None:
            poll["settled"] = True
            try:
                await self._save_state()
            except (_HoldLost, _StateNotSaved) as exc:
                logger.warning(
                    "Zulip poll %s is settled, but that could not be saved "
                    "(this process may no longer hold the bridge): once "
                    "another process listens, it reads the votes on it again, "
                    "and Switch refuses them as the card is already answered",
                    poll_ref,
                    exc_info=exc.__cause__,
                )

    async def _poll_label(
        self, agent_name: str, speaker: AgentBot | None
    ) -> str | None:
        """The name heading a poll's question: none where the agent's own bot
        posts it."""
        if speaker is not None:
            return None
        return (await self.agent_rendering(agent_name)).field_label

    async def _poll_poster(self, poll: dict[str, Any]) -> AgentBot | None:
        """The agent's bot that posted a poll, which alone may retitle it, or
        None where the Switch bot did. One Switch doesn't know is looked for
        again first (`_relearn_agent_bots`); a bot let go of since is logged,
        and the Switch bot asked, for Zulip to refuse in its words."""
        by = poll.get("by")
        if not isinstance(by, int) or self._agent_bots is None:
            return None
        bot = self._agent_bots.of_user(by)
        if bot is None and await self._relearn_agent_bots():
            bot = self._agent_bots.of_user(by)
        if bot is None:
            logger.warning(
                "The agent's bot that posted a Zulip poll (user %s) is not one "
                "Switch posts as now, so the poll can't be retitled",
                by,
            )
        return bot

    def _person_name(self, external_user_id: str) -> str | None:
        if not external_user_id.isdigit():
            return None
        person = self._people.get(int(external_user_id))
        return person.name if person is not None else None

    # ── Threads and placement ────────────────────────────────────────────────

    async def _root_of(
        self, message_id: int, stream_id: int, topic: str, raw: str
    ) -> int:
        """The id of the message rooting the conversation `message_id` is in.

        In a topic, the topic's first message. In general chat, the message
        itself, unless it quote-replies to a message in general chat, which
        continues that message's conversation."""
        if topic:
            return await self._topic_root(stream_id, topic)
        root = message_id
        quoted = ztext.quoted_message(raw, stream_id)
        if quoted is not None:
            known = self._general_roots.get(quoted)
            if known is not None:
                root = known
            else:
                place = await self._place_of(quoted, missing_ok=True)
                if place is not None and place == (stream_id, ""):
                    root = quoted
        self._general_roots.put(message_id, root)
        return root

    async def _topic_root(self, stream_id: int, topic: str) -> int:
        """The id of a topic's first message: the root of the thread it is."""
        key = (stream_id, topic.lower())
        known = self._topic_roots.get(key)
        if known is not None:
            return known
        answer = await self._call(
            "GET",
            "/api/v1/messages",
            params={
                "anchor": "oldest",
                "num_before": "0",
                "num_after": "1",
                "apply_markdown": "false",
                "allow_empty_topic_name": "true",
                "narrow": json.dumps(
                    [
                        {"operator": "channel", "operand": stream_id},
                        {"operator": "topic", "operand": topic},
                    ]
                ),
            },
        )
        messages = answer.get("messages", [])
        if not messages:
            raise BridgeOperationError(f"Zulip has no message in topic {topic!r}.")
        root = int(messages[0]["id"])
        self._topic_roots.put(key, root)
        self._places.put(root, (stream_id, str(messages[0].get("subject", topic))))
        self._note_moved_in(root, messages[0])
        return root

    async def _place_of(
        self, message_id: int, *, missing_ok: bool
    ) -> tuple[int, str] | None:
        """The channel and topic a message is in now, or None for a direct
        message, or (with `missing_ok`) one Zulip no longer has."""
        known = self._places.get(message_id)
        if known is not None:
            return known
        try:
            answer = await self._call(
                "GET",
                f"/api/v1/messages/{message_id}",
                params={"apply_markdown": "false", "allow_empty_topic_name": "true"},
            )
        except ZulipError as exc:
            if missing_ok and not transient(exc) and not dead_bot(exc):
                return None
            raise
        message = answer["message"]
        if message.get("type") != "stream":
            return None
        place = (int(message["stream_id"]), str(message.get("subject", "")))
        self._places.put(message_id, place)
        self._note_moved_in(message_id, message)
        return place

    def _note_moved_in(self, message_id: int, message: dict[str, Any]) -> None:
        """Remember the channel a message was first posted in, where Switch
        doesn't remember it and Zulip's edit history (newest first, each move
        naming the channel it took the message from) shows a move. That holds
        across restarts, but only where the organization shows message moves
        in its edit history, as it does unless an admin turned that off."""
        first: int | None = None
        for edit in message.get("edit_history") or []:
            if isinstance(edit, dict) and isinstance(edit.get("prev_stream"), int):
                first = edit["prev_stream"]
        if first is not None and self._channels_of.get(message_id) is None:
            self._channels_of.put(message_id, str(first))

    def _general_chat(self, stream: _Stream) -> Literal["only", "allowed", "forbidden"]:
        policy = stream.topics_policy
        if policy == "inherit":
            policy = self._realm_topics_policy
        if policy == "empty_topic_only":
            return "only"
        if policy == "disable_empty_topic":
            return "forbidden"
        return "allowed"

    async def _topic_for(
        self, channel_id: str, thread_root_id: str | None, content: str
    ) -> str:
        """The topic a post goes in: its thread's, which is general chat for a
        conversation that started there; otherwise a new topic named after its
        first line, or general chat in a channel that has only that. A direct
        chat has no topics."""
        if _dm_user(channel_id) is not None:
            return ""
        stream = await self._stream(int(channel_id))
        general = self._general_chat(stream)
        if general == "only":
            return ""
        if thread_root_id is not None and thread_root_id.isdigit():
            place = await self._place_of(int(thread_root_id), missing_ok=True)
            if place is not None and (place[1] or general == "allowed"):
                return place[1]
        return await self._free_topic(int(channel_id), content)

    async def _free_topic(self, stream_id: int, content: str) -> str:
        topic = ztext.new_topic(
            self._render_outbound(content), self._topic_limit, self._known_name
        )
        for number in range(1, _TOPIC_SUFFIXES + 1):
            candidate = (
                topic
                if number == 1
                else ztext.suffixed_topic(topic, str(number), self._topic_limit)
            )
            if not await self._topic_taken(stream_id, candidate):
                return candidate
        return ztext.suffixed_topic(topic, secrets.token_hex(2), self._topic_limit)

    async def _topic_taken(self, stream_id: int, topic: str) -> bool:
        if self._topic_roots.get((stream_id, topic.lower())) is not None:
            return True
        answer = await self._call(
            "GET",
            "/api/v1/messages",
            params={
                "anchor": "newest",
                "num_before": "1",
                "num_after": "0",
                "apply_markdown": "false",
                "narrow": json.dumps(
                    [
                        {"operator": "channel", "operand": stream_id},
                        {"operator": "topic", "operand": topic},
                    ]
                ),
            },
        )
        return bool(answer.get("messages"))

    # ── Posting ──────────────────────────────────────────────────────────────

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        """Post as the bot with the agent's name at the head, split at Zulip's
        limit; the reference returned is the first part's.

        Into the thread's topic, or general chat for a conversation that
        started there. A post outside any thread starts a topic of its own,
        named after its first line, so it roots its own thread. In a direct
        chat (`dm:<user id>`) there are no threads.

        A rate limit Zulip asks to be waited out longer than a send waits is
        `PlatformThrottled`, and a refusal Zulip would repeat `PlatformRefused`
        with its words, whether it came with the post or with the look-ups
        that place it.

        An agent with a Zulip bot of its own (`_speaker`) posts as it, under
        its own name and picture, with no name at the head. Where its bot
        can no longer post there (`_lose_speaker`), the post goes through
        the Switch bot instead, named."""
        try:
            return await self._with_speaker(
                channel_id,
                sender_name,
                partial(
                    self._send,
                    channel_id=channel_id,
                    sender_name=sender_name,
                    content=content,
                    thread_root_id=thread_root_id,
                    room_wide_mention=room_wide_mention,
                ),
            )
        except ZulipError as exc:
            refusal = self._refusal(exc, f"a post to {channel_id}")
            if refusal is exc:
                raise
            raise refusal from exc

    async def _send(
        self,
        speaker: AgentBot | None,
        *,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None,
        room_wide_mention: bool,
    ) -> str:
        """`send_message` as `speaker`, or the Switch bot where it is None,
        raising Zulip's refusal as it is."""
        body = await self._labelled(sender_name, content, room_wide_mention, speaker)
        topic = await self._topic_for(channel_id, thread_root_id, content)
        try:
            return await self._post_parts(
                channel_id, topic, body, thread_root_id, speaker
            )
        except ZulipError as exc:
            if not (room_wide_mention and exc.code in WILDCARD_MENTION_REFUSED):
                raise
            logger.warning(
                "Zulip channel %s refused the bot's mention of everyone (%s); "
                "posting without it, with a note saying so",
                channel_id,
                exc.msg,
            )
        rest = content.removeprefix(self.channel_mention or "").lstrip()
        unpaged = await self._labelled(
            sender_name,
            f"{rest}\n\n{WILDCARD_MENTION_NOTE}",
            room_wide_mention=False,
            speaker=speaker,
        )
        return await self._post_parts(
            channel_id, topic, unpaged, thread_root_id, speaker
        )

    async def _with_speaker[T](
        self,
        channel_id: str,
        agent_name: str,
        attempt: Callable[[AgentBot | None], Awaitable[T]],
    ) -> T:
        """`attempt` as the agent's own bot, or as the Switch bot where the
        agent has none here, or where Zulip refused its bot something it
        would refuse again: a bot it no longer takes, a channel out of its
        reach or whose posting rules leave it out, a topic it may not start.
        A bot Zulip no longer takes is let go of; one refused anything else
        posts here through the Switch bot for a while, once the Switch bot
        could. What the Switch bot is refused, it is raised as is."""
        speaker = await self._speaker(channel_id, agent_name)
        if speaker is None:
            return await attempt(None)
        try:
            return await attempt(speaker)
        except AgentBotRefused as exc:
            if transient(exc):
                raise
            refused = exc
        if dead_bot(refused):
            await self._forget_dead_bot(speaker, refused)
            return await attempt(None)
        done = await attempt(None)
        self._lose_speaker(speaker, channel_id, refused)
        return done

    async def _speaker(self, channel_id: str, agent_name: str) -> AgentBot | None:
        """The agent's own bot, to post in the channel as; None where the
        Switch bot posts for the agent: in a direct chat, for an agent with
        no bot of its own, and in a channel its bot could not post in lately.

        The bot is added to the channel before its first post there, once in
        each process: a private channel takes posts from its members alone.
        A public one takes them from anyone, so where Zulip won't add the bot
        to one, it posts there all the same."""
        if self._agent_bots is None or _dm_user(channel_id) is not None:
            return None
        bot = self._agent_bots.of_agent(agent_name)
        if (
            bot is None
            and any(a.name == agent_name for a in self._known_agents or [])
            and await self._relearn_agent_bots()
        ):
            bot = self._agent_bots.of_agent(agent_name)
        if bot is None:
            return None
        place = (bot.user_id, int(channel_id))
        since = self._speakerless.get(place)
        if since is not None:
            if time.monotonic() - since < self.speakerless_seconds:
                return None
            del self._speakerless[place]
        if place in self._bot_channels:
            return bot
        try:
            await self._add_bots(place[1], [bot.user_id])
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                raise
            if (await self._stream(place[1])).private:
                self._lose_speaker(bot, channel_id, exc)
                return None
            logger.warning(
                "Zulip would not add the bot of agent %s to public channel %s, "
                "so it posts there without being in it: %s",
                bot.agent_name,
                channel_id,
                exc,
            )
            self._bot_channels.add(place)
        return bot

    def _lose_speaker(self, bot: AgentBot, channel_id: str, exc: ZulipError) -> None:
        """The agent's bot was refused in this channel: the agent posts here
        through the Switch bot for a while, named."""
        place = (bot.user_id, int(channel_id))
        self._bot_channels.discard(place)
        self._speakerless[place] = time.monotonic()
        logger.warning(
            "The bot of agent %s can't post in Zulip channel %s (%s), so the "
            "agent posts there through the Switch bot for %gs",
            bot.agent_name,
            channel_id,
            exc,
            self.speakerless_seconds,
        )

    async def _forget_dead_bot(self, bot: AgentBot, exc: ZulipError) -> None:
        """Let go of an agent's bot Zulip no longer takes, until the agents'
        bots are next brought in line."""
        assert self._agent_bots is not None
        logger.error(
            "Zulip no longer takes the bot of agent %s (%s), so the agent "
            "posts through the Switch bot until the bridge next brings the "
            "agents' bots in line: when it restarts, or an agent changes",
            bot.agent_name,
            exc,
        )
        await self._agent_bots.forget(bot.agent_id)
        self._learn_agent_mentions()

    async def _watch_agent_dms(self) -> None:
        """Answer what people write to an agent's bot directly, which nobody
        hears: Switch listens through its own bot alone. Each is told where
        the agent answers, once in a while for each sender, and marked read
        so it is answered once. Only while this process holds the bridge:
        whoever holds it next does the same."""
        while True:
            await asyncio.sleep(self.agent_dm_seconds)
            if not self.still_holds():
                continue
            try:
                await self._retry_agent_bots()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Could not try the agents' Zulip bots again: %s", exc)
            for bot in self._agent_bots.known() if self._agent_bots else []:
                if not self.still_holds():
                    break
                try:
                    await self._answer_agent_dms(bot)
                except asyncio.CancelledError:
                    raise
                except AgentBotRefused as exc:
                    if dead_bot(exc):
                        await self._forget_dead_bot(bot, exc)
                    else:
                        logger.warning(
                            "Could not answer the direct messages to the Zulip "
                            "bot of agent %s: %s",
                            bot.agent_name,
                            exc,
                        )
                except Exception as exc:
                    logger.warning(
                        "Could not answer the direct messages to the Zulip bot "
                        "of agent %s: %s",
                        bot.agent_name,
                        exc,
                    )

    async def _answer_agent_dms(self, bot: AgentBot) -> None:
        answer = await self._call_as(
            bot,
            "GET",
            "/api/v1/messages",
            params={
                "anchor": "newest",
                "num_before": str(_UNREAD_PAGE),
                "num_after": "0",
                "apply_markdown": "false",
                "narrow": json.dumps(
                    [
                        {"operator": "is", "operand": "dm"},
                        {"operator": "is", "operand": "unread"},
                    ]
                ),
            },
        )
        answered: list[int] = []
        for message in answer.get("messages", []):
            try:
                await self._answer_agent_dm(bot, message)
            except ZulipError as exc:
                if isinstance(exc, AgentBotRefused) and dead_bot(exc):
                    raise
                if transient(exc):
                    logger.warning(
                        "Could not answer direct message %s to the bot of agent "
                        "%s for now, so it is answered later: %s",
                        message["id"],
                        bot.agent_name,
                        exc,
                    )
                    continue
                if not isinstance(exc, AgentBotRefused):
                    raise
                logger.warning(
                    "Zulip refused the pointer the bot of agent %s sends in "
                    "answer to direct message %s, so it is not sent: %s",
                    bot.agent_name,
                    message["id"],
                    exc,
                )
            answered.append(int(message["id"]))
        if not answered:
            return
        await self._call_as(
            bot,
            "POST",
            "/api/v1/messages/flags",
            data={"messages": json.dumps(answered), "op": "add", "flag": "read"},
        )

    async def _answer_agent_dm(self, bot: AgentBot, message: dict[str, Any]) -> None:
        """Tell the person who wrote to the agent's bot where the agent
        answers, unless it is the bot's own, a bot's, or in a conversation
        the Switch bot is in, which Switch hears. Once in a while for each
        conversation and for each sender whatever the conversation, as for
        the Switch bot's groups (`_point_group`)."""
        sender_id = int(message["sender_id"])
        if sender_id == bot.user_id or (await self._person(sender_id)).is_bot:
            return
        recipients = message.get("display_recipient")
        ids = sorted(
            {int(r["id"]) for r in recipients if isinstance(r, dict)}
            if isinstance(recipients, list)
            else {sender_id}
        )
        others = [user_id for user_id in ids if user_id != bot.user_id]
        if self._bot_user_id in others:
            return
        await self._post_paced_as(
            bot,
            (
                f"agent-dm-sender:{bot.user_id}:{sender_id}",
                f"agent-dm:{bot.user_id}:" + ",".join(map(str, others)),
            ),
            {
                "type": "direct",
                "to": json.dumps(others),
                "content": self._agent_dm_pointer(),
                "read_by_sender": "true",
            },
        )

    def _agent_dm_pointer(self) -> str:
        switch = (
            f"@_**{self._bot_name}|{self._bot_user_id}**"
            if self._bot_name and self._bot_user_id is not None
            else "the Switch bot"
        )
        return (
            "I don't read direct messages. Mention me in a channel Switch is "
            f"in and I'll answer there, or write to {switch} to talk to Switch "
            "privately."
        )

    async def _call_as(
        self, speaker: AgentBot | None, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        """A call as the agent's bot, Zulip's refusal raised as
        `AgentBotRefused`, or as the Switch bot where it is None."""
        if speaker is None:
            return await self._call(method, path, **kwargs)
        try:
            return await call(speaker.client, method, path, **kwargs)
        except ZulipError as exc:
            raise AgentBotRefused.of(exc) from exc

    async def _author_of(self, message_ref: str) -> AgentBot | None:
        """The agent's bot that posted a message, or None where the Switch bot
        did: only a message's author may change it. An author Switch doesn't
        know is looked for among the agents' bots again first
        (`_relearn_agent_bots`)."""
        if self._agent_bots is None or not message_ref.isdigit():
            return None
        user_id = self._authors.get(message_ref)
        if user_id is None:
            answer = await self._call(
                "GET",
                f"/api/v1/messages/{message_ref}",
                params={"apply_markdown": "false", "allow_empty_topic_name": "true"},
            )
            user_id = int(answer["message"]["sender_id"])
            self._authors.put(message_ref, user_id)
        bot = self._agent_bots.of_user(user_id)
        if (
            bot is None
            and user_id not in (0, self._bot_user_id)
            and await self._relearn_agent_bots()
        ):
            bot = self._agent_bots.of_user(user_id)
        return bot

    async def _post_parts(
        self,
        channel_id: str,
        topic: str,
        body: str,
        thread_root_id: str | None,
        speaker: AgentBot | None,
    ) -> str:
        """Post `body` split at Zulip's limit, returning the first part's id.

        A refusal of the first part is raised as Zulip's own error, nothing
        having gone out; one part way through is `MessagePartlySent`."""
        parts = self._parts(body)
        first: str | None = None
        for index, part in enumerate(parts):
            try:
                if first is None:
                    topic, sent = await self._post_opening(
                        channel_id, topic, part, speaker
                    )
                else:
                    sent = await self._post_to(channel_id, topic, part, speaker)
            except (ZulipError, httpx.HTTPError) as exc:
                if first is None:
                    raise
                logger.error(
                    "Only %d of %d parts of a message reached Zulip channel %s: %s",
                    index,
                    len(parts),
                    channel_id,
                    exc,
                )
                await self._note_truncation(
                    channel_id, topic, index, len(parts), speaker
                )
                raise MessagePartlySent(
                    platform="Zulip", first_ref=first, delivered=index, total=len(parts)
                ) from exc
            if first is None:
                first = str(sent["id"])
                self._after_post(channel_id, topic, int(first), thread_root_id)
        assert first is not None
        return first

    def _parts(self, body: str) -> list[str]:
        """`body` split at Zulip's limit, without a part of blank lines alone
        where a split left one: Zulip refuses an empty message."""
        return [
            part for part in split_markdown(body, self._message_limit) if part.strip()
        ]

    async def _post_opening(
        self, channel_id: str, topic: str, content: str, speaker: AgentBot | None
    ) -> tuple[str, dict[str, Any]]:
        """Post a message's first part in `topic`, and where it went with
        Zulip's answer. In a channel that lets only some people start topics,
        none of them the bot or its owner, a new topic goes to general chat
        instead, where the channel has one and it already has messages; where
        it has none that takes the post, the refusal says what to change. An
        agent's bot refused is refused as it is: the Switch bot tries next
        (`_with_speaker`)."""
        try:
            return topic, await self._post_to(channel_id, topic, content, speaker)
        except ZulipError as exc:
            if not (topic and new_topic_refused(exc)) or speaker is not None:
                raise
            refused = exc
        if self._general_chat(await self._stream(int(channel_id))) != "forbidden":
            logger.warning(
                "Zulip channel %s lets the bot start no topics, so a post that "
                "would have started one goes to general chat",
                channel_id,
            )
            try:
                return "", await self._post_to(channel_id, "", content, None)
            except ZulipError as exc:
                if not new_topic_refused(exc):
                    raise
                refused = exc
        raise PlatformRefused(
            f"Zulip refused a new topic in {channel_id}: {refused}",
            reason=(
                "the channel lets only some people start topics, and neither the "
                "Switch bot nor its owner is one of them. A Zulip admin can add "
                "either under the channel's Who can start new topics setting. "
                "Replies in an existing topic still get through."
            ),
            channel_reachable=True,
        ) from refused

    def _after_post(
        self, channel_id: str, topic: str, message_id: int, thread_root_id: str | None
    ) -> None:
        """Remember where a post went: its topic's root when it started one,
        and its conversation when it went into general chat."""
        self._channels_of.put(message_id, channel_id)
        if _dm_user(channel_id) is not None:
            return
        stream_id = int(channel_id)
        self._places.put(message_id, (stream_id, topic))
        if topic:
            key = (stream_id, topic.lower())
            if self._topic_roots.get(key) is None and thread_root_id is None:
                self._topic_roots.put(key, message_id)
        else:
            root = (
                int(thread_root_id)
                if thread_root_id and thread_root_id.isdigit()
                else message_id
            )
            self._general_roots.put(message_id, self._general_roots.get(root) or root)

    async def _post_to(
        self, channel_id: str, topic: str, content: str, speaker: AgentBot | None
    ) -> dict[str, Any]:
        """Post one message as `speaker`, or the Switch bot where it is None,
        remembering who posted it (`_author_of`)."""
        user = _dm_user(channel_id)
        if user is not None:
            data = {"type": "direct", "to": json.dumps([user]), "content": content}
        else:
            data = {
                "type": "stream",
                "to": channel_id,
                "topic": topic,
                "content": content,
            }
        sent = await self._post_message({**data, "read_by_sender": "true"}, speaker)
        if self._bot_user_id is not None or speaker is not None:
            self._authors.put(
                str(sent["id"]),
                speaker.user_id if speaker is not None else self._bot_user_id or 0,
            )
        return sent

    async def _post_message(
        self, data: dict[str, str], speaker: AgentBot | None
    ) -> dict[str, Any]:
        """`POST /messages`, sitting out a short rate-limit wait once."""
        try:
            return await self._call_as(speaker, "POST", "/api/v1/messages", data=data)
        except ZulipError as exc:
            wait = exc.retry_after
            if (
                not throttled(exc)
                or wait is None
                or wait > self.send_throttle_wait_seconds
            ):
                raise
            await asyncio.sleep(wait)
            return await self._call_as(speaker, "POST", "/api/v1/messages", data=data)

    def _refusal(self, exc: ZulipError, what: str) -> Exception:
        """What a refused send is raised as: see `send_message`."""
        self._noticed(exc)
        if throttled(exc):
            return PlatformThrottled(
                f"Zulip rate-limited {what}: {exc}",
                retry_after=exc.retry_after or DEFAULT_RETRY_AFTER,
            )
        if transient(exc) or dead_bot(exc):
            return exc
        if channel_gone(exc):
            return PlatformRefused(
                f"Zulip refused {what}: {exc}",
                reason=(
                    "the Switch bot can no longer post in this channel. Zulip "
                    f"said: {exc.msg}"
                ),
                channel_reachable=False,
            )
        return PlatformRefused(
            f"Zulip refused {what}: {exc}",
            reason=f"Zulip said: {exc.msg}",
            channel_reachable=True,
        )

    async def _note_truncation(
        self,
        channel_id: str,
        topic: str,
        delivered: int,
        total: int,
        speaker: AgentBot | None,
    ) -> None:
        notice = (
            f"*Only {delivered} of {total} parts of this message could be "
            "delivered; Zulip refused the rest.*"
        )
        try:
            await self._post_to(channel_id, topic, notice, speaker)
        except (ZulipError, httpx.HTTPError) as exc:
            logger.error(
                "Could not tell Zulip channel %s that a message is cut short; "
                "nothing there says so: %s",
                channel_id,
                exc,
            )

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
        """Upload the file and post a link to it, as Zulip's own clients do.
        A file Zulip refuses is named in the post with Zulip's reason."""
        return await self.send_attachments(
            channel_id,
            sender_name,
            [OutboundAttachment(filename=filename, mimetype=mimetype, data=data)],
            caption,
            thread_root_id,
        )

    async def send_attachments(
        self,
        channel_id: str,
        sender_name: str,
        files: list[OutboundAttachment],
        caption: str | None = None,
        thread_root_id: str | None = None,
    ) -> str | None:
        """Upload every file and post one message linking them all, under the
        caption. A file Zulip refuses is named there with Zulip's reason.

        Uploaded by whoever posts the message: Zulip lets only a file's
        uploader share it in a message."""

        async def attempt(speaker: AgentBot | None) -> str:
            lines = [caption] if caption else []
            for file in files:
                lines.append(await self._upload_link(file, speaker))
            return await self._send(
                speaker,
                channel_id=channel_id,
                sender_name=sender_name,
                content="\n".join(lines),
                thread_root_id=thread_root_id,
                room_wide_mention=False,
            )

        try:
            return await self._with_speaker(channel_id, sender_name, attempt)
        except ZulipError as exc:
            refusal = self._refusal(exc, f"a post to {channel_id}")
            if refusal is exc:
                raise
            raise refusal from exc

    async def _upload_link(
        self, file: OutboundAttachment, speaker: AgentBot | None
    ) -> str:
        """A link to `file` once uploaded, or a line naming it with the reason
        Zulip would not take it. An outage or a dead bot is raised, an
        agent's bot Zulip no longer takes as Zulip's refusal, for the Switch
        bot to upload it instead (`_with_speaker`)."""
        try:
            uploaded = await self._call_as(
                speaker,
                "POST",
                "/api/v1/user_uploads",
                files={"file": (file.filename, file.data, file.mimetype)},
            )
        except ZulipError as exc:
            if speaker is not None and dead_bot(exc):
                raise
            if transient(exc) or dead_bot(exc):
                refusal = self._refusal(exc, f"the upload of {file.filename}")
                if refusal is exc:
                    raise
                raise refusal from exc
            return f"*sent {file.filename}, which Zulip would not take: {exc.msg}*"
        return f"[{file.filename}]({uploaded['url']})"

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
        """One 👀 from the Switch bot, whichever bot the agent posts as: Zulip
        lets only the account that added a reaction take it away, so marks
        from one account are always removable, and agents marking one message
        share it, as on Slack.

        A mark already as asked is fine, which a restart's reconciliation
        relies on. A rate limit holds every mark back for the wait Zulip asked
        for (`ZulipReactionsRateLimited`), and an outage is raised as itself,
        both to be tried again; anything else Zulip refuses, it will refuse
        again.

        Only a message id names a Zulip message. A card press is relayed under
        a reference of its own (`<card>#press:<button>:<sender>`) with no
        message behind it, so it is not marked."""
        if not message_ref.isdigit():
            logger.warning("Cannot mark %s: not a Zulip message id.", message_ref)
            return
        cooldown = self._reactions_cooldown
        waiting = cooldown.remaining()
        if waiting > 0:
            raise ZulipReactionsRateLimited(
                f"Zulip is rate limiting the bot; not asking for {waiting:.0f}s."
            )
        emoji = _ACTIVITY_EMOJI[mark]
        path = f"/api/v1/messages/{message_ref}/reactions"
        try:
            if on:
                await self._call("POST", path, data={"emoji_name": emoji})
            else:
                await self._call("DELETE", path, params={"emoji_name": emoji})
        except ZulipError as exc:
            if exc.code in REACTION_AS_ASKED:
                return
            if exc.code == "RATE_LIMIT_HIT":
                delay = exc.retry_after or _REACTIONS_RETRY_SECONDS
                cooldown.start(delay)
                raise ZulipReactionsRateLimited(
                    f"Zulip is rate limiting the bot; not asking for {delay:.0f}s."
                ) from exc
            if transient(exc) or dead_bot(exc):
                self._noticed(exc)
                raise
            raise ActivityMarkRefused(
                f"Zulip refused to {'add' if on else 'remove'} the {mark} reaction on "
                f"{message_ref}: {exc.msg}"
            ) from exc

    async def send_ui_message(
        self,
        channel_id: str,
        sender_name: str,
        spec: UISpec,
        fallback_text: str,
        thread_root_id: str | None,
        *,
        room_wide_mention: bool,
    ) -> str | None:
        """The card as Markdown in place of the body, as on Slack, then its
        buttons as a poll in the same place, where a vote is a press. Buttons
        a poll can't show as written are listed in the card instead, to be
        answered in words, and so are those of a poll Zulip refuses, under
        the card. The card's post is the Markdown one; the poll is kept with
        it (`card_ref`)."""
        labels = polls.button_labels(
            [self._poll_text(b.label) for b in card_buttons(spec)]
        )
        text = _card_markdown(spec, with_buttons=labels is None)
        if room_wide_mention and self.channel_mention:
            text = f"{self.channel_mention} {text}"
        card_ref = await self.send_message(
            channel_id,
            sender_name,
            text,
            thread_root_id,
            room_wide_mention=room_wide_mention,
        )
        if labels is None or card_ref is None:
            return card_ref
        root = spec.elements[spec.root].props
        title = root.title if isinstance(root, CardProps) and root.title else None
        thread = thread_root_id or card_ref
        speaker: AgentBot | None = None
        try:
            speaker = await self._author_of(card_ref)
            question = self._poll_text(
                polls.poll_question(
                    await self._poll_label(sender_name, speaker),
                    title or "Choose one",
                    self._known_name,
                )
            )
            topic = await self._topic_for(channel_id, card_ref, "")
            sent = await self._post_to(
                channel_id, topic, polls.poll_content(question, labels), speaker
            )
        except (ZulipError, httpx.HTTPError) as exc:
            logger.error(
                "Zulip would not take the poll for the buttons of card %s in "
                "channel %s, so they can't be pressed there and are listed "
                "under it instead: %s",
                card_ref,
                channel_id,
                exc,
            )
            await self._list_buttons(channel_id, card_ref, thread, labels, speaker)
            return card_ref
        poll_ref = str(sent["id"])
        self._after_post(channel_id, topic, int(poll_ref), thread)
        await self._remember_poll(
            poll_ref,
            {
                "channel": channel_id,
                "thread": thread,
                "options": len(labels),
                "question": question,
                "settled": False,
                "seen": [],
                "card_ref": card_ref,
                **_poster(speaker),
            },
            f"card {card_ref}",
        )
        return card_ref

    def draws_admin_cards(self) -> bool:
        return True

    async def admin_card(
        self,
        channel_id: str,
        content: str,
        spec: UISpec,
        thread_root_id: str | None,
        *,
        fallback: str,
        expires_at: datetime | None,
    ) -> str | None:
        """The notice as `admin_message` posts it, with when it expires in
        each reader's own time, then its buttons as a poll from the Switch
        bot in the same place, where a vote presses the button its option
        stands for, by the button's own action and value (`presses`): a
        poll's options never change, so a vote names the same button however
        the notice is drawn again. The notice's post is the card's.

        Where this bridge hears no votes or the buttons don't fit a poll, it
        goes as `fallback`, which says what to type; where Zulip refuses the
        poll, the notice is rewritten as `fallback`."""
        labels = polls.button_labels(
            [self._poll_text(button.label) for button in card_buttons(spec)]
        )
        if labels is None or self._on_interaction is None:
            logger.warning(
                "Posting a notice to Zulip channel %s as its typed text, without "
                "a poll: %s",
                channel_id,
                "this bridge hears no votes"
                if self._on_interaction is None
                else "its buttons don't fit a poll",
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        card_ref = await self.admin_message(
            channel_id, content, thread_root_id, drawn=_expiry(expires_at)
        )
        if card_ref is None:
            return None
        try:
            await self._post_admin_poll(
                channel_id, card_ref, thread_root_id, spec, labels
            )
        except (ZulipError, httpx.HTTPError) as exc:
            logger.error(
                "Zulip would not take the poll for the buttons of notice %s in "
                "channel %s, so the notice says what to type instead: %s",
                card_ref,
                channel_id,
                exc,
            )
            await self._admin_typed(channel_id, card_ref, thread_root_id, fallback)
        return card_ref

    async def _admin_typed(
        self,
        channel_id: str,
        card_ref: str,
        thread_root_id: str | None,
        fallback: str,
    ) -> None:
        """The notice rewritten as `fallback`, which says what to type, or
        posted under it where Zulip won't take the edit either."""
        try:
            await self._edit(
                card_ref,
                await self._labelled(
                    self._bridge_display_name(),
                    self.translate_outbound(fallback),
                    False,
                    None,
                ),
            )
        except (ZulipError, httpx.HTTPError, BridgeOperationError) as exc:
            logger.warning(
                "Zulip refused to rewrite notice %s in channel %s as its typed "
                "text, so that follows it: %s",
                card_ref,
                channel_id,
                exc,
            )
            await self.admin_message(channel_id, fallback, thread_root_id or card_ref)

    async def _post_admin_poll(
        self,
        channel_id: str,
        card_ref: str,
        thread_root_id: str | None,
        spec: UISpec,
        labels: list[str],
    ) -> None:
        """The poll of a notice's buttons, under it, from the Switch bot.
        Raises what Zulip refused it with."""
        thread = thread_root_id or card_ref
        root = spec.elements[spec.root].props
        title = root.title if isinstance(root, CardProps) and root.title else None
        question = self._poll_text(
            polls.poll_question(None, title or "Choose one", self._known_name)
        )
        topic = await self._topic_for(channel_id, card_ref, "")
        sent = await self._post_to(
            channel_id, topic, polls.poll_content(question, labels), None
        )
        poll_ref = str(sent["id"])
        self._after_post(channel_id, topic, int(poll_ref), thread)
        await self._remember_poll(
            poll_ref,
            {
                "channel": channel_id,
                "thread": thread,
                "options": len(labels),
                "question": question,
                "settled": False,
                "seen": [],
                "card_ref": card_ref,
                "presses": [list(button_action(b)) for b in card_buttons(spec)],
            },
            f"notice {card_ref}",
        )

    async def update_admin_card(
        self,
        channel_id: str,
        message_ref: str,
        content: str,
        spec: UISpec | None,
        expires_at: datetime | None,
    ) -> None:
        """Rewrite the notice as `content`, and keep its poll open while the
        buttons of `spec` are among the ones it offers (an invite notice with
        fewer agents left to invite). Otherwise the poll is closed, and a new
        one posted under the notice for buttons it doesn't offer (Ask again
        once Approve and Drop expired). A vote on an option whose button is
        gone is answered as a press on that button would be.

        Asked by the process that hears the votes, which keeps the polls; one
        it doesn't know of is logged, and the notice left as it is."""
        try:
            await self._edit(
                message_ref,
                await self._labelled(
                    self._bridge_display_name(),
                    self._admin_body(
                        self.translate_outbound(content), _expiry(expires_at)
                    ),
                    False,
                    None,
                ),
            )
        except (ZulipError, httpx.HTTPError, BridgeOperationError) as exc:
            logger.warning(
                "Zulip refused to rewrite the notice %s in channel %s, so it keeps "
                "its words: %s",
                message_ref,
                channel_id,
                exc,
            )
        presses = (
            [list(button_action(b)) for b in card_buttons(spec)]
            if spec is not None
            else []
        )
        open_polls = [
            (poll_ref, poll)
            for poll_ref, poll in self._poll_records.items()
            if poll.get("card_ref") == message_ref and not poll.get("settled")
        ]
        if not open_polls and presses:
            logger.warning(
                "The poll of notice %s in Zulip channel %s is not remembered, so "
                "its buttons are left as they were",
                message_ref,
                channel_id,
            )
            return
        kept = False
        for poll_ref, poll in open_polls:
            offered = poll.get("presses")
            if (
                presses
                and isinstance(offered, list)
                and all(press in offered for press in presses)
            ):
                kept = True
                continue
            try:
                await self._call(
                    "POST",
                    "/api/v1/submessage",
                    data=polls.retitle(
                        poll_ref, polls.settled_question(poll["question"], "closed")
                    ),
                )
            except (ZulipError, httpx.HTTPError) as exc:
                logger.warning(
                    "Could not retitle the poll %s of notice %s as closed: %s",
                    poll_ref,
                    message_ref,
                    exc,
                )
            await self._poll_settled(poll_ref)
        if spec is None or not presses or kept:
            return
        labels = polls.button_labels(
            [self._poll_text(button.label) for button in card_buttons(spec)]
        )
        if labels is None:
            logger.warning(
                "The new buttons of notice %s in Zulip channel %s don't fit a "
                "poll, so it offers none",
                message_ref,
                channel_id,
            )
            return
        thread = next(
            (str(poll["thread"]) for _ref, poll in open_polls if poll.get("thread")),
            None,
        )
        try:
            await self._post_admin_poll(channel_id, message_ref, thread, spec, labels)
        except (ZulipError, httpx.HTTPError) as exc:
            logger.error(
                "Zulip would not take the poll for the new buttons of notice %s "
                "in channel %s, so it offers none: %s",
                message_ref,
                channel_id,
                exc,
            )

    async def _list_buttons(
        self,
        channel_id: str,
        card_ref: str,
        thread: str,
        labels: list[str],
        speaker: AgentBot | None,
    ) -> None:
        """Say under a card whose poll Zulip refused what its buttons were,
        to be answered in words."""
        notice = "\n".join(
            [
                "*Zulip would not show the buttons of the card above as a poll, "
                "so they can't be pressed. Reply with one instead:*",
                *(f"[{label}]" for label in labels),
            ]
        )
        try:
            topic = await self._topic_for(channel_id, card_ref, "")
            sent = await self._post_to(channel_id, topic, notice, speaker)
        except (ZulipError, httpx.HTTPError) as exc:
            logger.error(
                "Could not list the buttons of card %s in Zulip channel %s "
                "either, so nothing there shows them: %s",
                card_ref,
                channel_id,
                exc,
            )
            return
        self._after_post(channel_id, topic, int(sent["id"]), thread)

    async def settle_card_press(
        self,
        interaction: InboundInteraction,
        label: str,
        *,
        author: str,
        spec: UISpec,
        body: str,
    ) -> None:
        """Retitle the card's poll with who pressed what. A card takes one
        answer: a later vote is told it was already answered. The press has
        reached the agent by now, so a retitle that fails is logged and the
        poll counted settled all the same: raising would hand the vote over
        again as a second press."""
        found = next(
            (
                (poll_ref, poll)
                for poll_ref, poll in self._poll_records.items()
                if poll.get("card_ref") == interaction.message_ref
            ),
            None,
        )
        if found is None:
            logger.warning(
                "Cannot show the press on card %s in Zulip channel %s: its poll "
                "is not remembered",
                interaction.message_ref,
                interaction.channel_id,
            )
            return
        poll_ref, poll = found
        question = polls.settled_question(
            poll["question"],
            f"{label} · pressed by {interaction.sender_display_name}",
        )
        try:
            await self._call_as(
                await self._poll_poster(poll),
                "POST",
                "/api/v1/submessage",
                data=polls.retitle(poll_ref, question),
            )
        except (ZulipError, httpx.HTTPError) as exc:
            logger.warning(
                "Zulip would not retitle poll %s with the card's answer: %s",
                poll_ref,
                exc,
            )
        await self._poll_settled(poll_ref)

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        await self._edit(
            message_ref, self.defuse_mass_mentions(self._render_outbound(new_content))
        )

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        """A turn or a card as text with the agent's name at the head; a card
        that offers one choice from a short list is followed by its poll."""
        if isinstance(content, RequestCard):
            pollable = self._pollable(content)
            if pollable is not None:
                return await self._post_poll_card(
                    channel_id, agent_name, content, thread_root_id, *pollable
                )
        return await self._rich_send(
            channel_id, agent_name, self.rich_fallback_text(content), thread_root_id
        )

    async def _rich_send(
        self, channel_id: str, agent_name: str, drawn: str, thread_root_id: str | None
    ) -> str:
        try:
            ref = await self.send_message(channel_id, agent_name, drawn, thread_root_id)
        except PlatformThrottled as limited:
            raise RichContentThrottled(
                retry_after=limited.retry_after, text=drawn
            ) from limited
        except Exception as error:
            raise RichContentFailed(
                f"Zulip could not send the message in channel {channel_id}: {error}",
                text=drawn,
            ) from error
        if ref is None:
            raise RichContentFailed(
                f"Zulip did not accept the message in channel {channel_id}.", text=drawn
            )
        return ref

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        """Redraw a card or a turn with the agent's name at its head again.

        A poll can't be edited: once its card is settled it is retitled with
        the outcome and the outcome said under it, once, and it is left as
        it is from then on, its record kept or not."""
        if self._settled_polls.get(message_ref) or self._wedged.get(message_ref):
            return
        if isinstance(content, RequestCard) and message_ref in self._poll_records:
            if content.request.state in (
                "resolved",
                "closed",
            ) and not self._poll_records[message_ref].get("settled"):
                await self._say_outcome(
                    channel_id, agent_name, content, message_ref, thread_root_id
                )
            return
        drawn = self.rich_fallback_text(content)
        speaker: AgentBot | None = None
        try:
            looked_from = time.monotonic()
            speaker = await self._author_of(message_ref)
            author = self._authors.get(message_ref)
            if speaker is None and author not in (None, 0, self._bot_user_id):
                if not self._agent_bots_known_since(looked_from):
                    raise RichContentFailed(
                        f"Zulip message {message_ref} was posted by user "
                        f"{author}, which Switch can't yet tell from an agent's "
                        "bot: the agents' bots couldn't be looked for again",
                        text=drawn,
                    )
                raise self._wedge(
                    message_ref,
                    drawn,
                    f"it was posted by an agent's bot (user {author}) Switch no "
                    "longer posts as, and only its author may edit it",
                )
            await self._edit(
                message_ref,
                await self._labelled(
                    agent_name, drawn, room_wide_mention=False, speaker=speaker
                ),
            )
        except RichContentFailed:
            raise
        except ZulipError as error:
            if (
                isinstance(error, AgentBotRefused)
                and dead_bot(error)
                and speaker is not None
            ):
                await self._forget_dead_bot(speaker, error)
                raise RichContentFailed(
                    f"Zulip no longer takes the bot of agent {speaker.agent_name} "
                    f"that posted message {message_ref}, and only its author "
                    "may edit it: Switch looks for the bot again first",
                    text=drawn,
                ) from error
            if throttled(error):
                raise RichContentThrottled(
                    retry_after=error.retry_after or DEFAULT_RETRY_AFTER, text=drawn
                ) from error
            raise RichContentFailed(
                f"Zulip could not update message {message_ref} in channel "
                f"{channel_id}: {error}",
                text=drawn,
            ) from error
        except Exception as error:
            raise RichContentFailed(
                f"Zulip could not update message {message_ref} in channel "
                f"{channel_id}: {error}",
                text=drawn,
            ) from error

    def _agent_bots_known_since(self, moment: float) -> bool:
        """Whether Switch knows every bot that can post for its agents as of
        `moment`: always, with no agent bots, and otherwise once the owner's
        bots were looked for since."""
        return self._agent_bots is None or (
            self._learned_at is not None and self._learned_at >= moment
        )

    def _wedge(self, message_ref: str, drawn: str, why: str) -> RichContentWedged:
        """Mark the message as one to change no more, and what to raise."""
        self._wedged.put(message_ref, True)
        return RichContentWedged(
            f"Zulip message {message_ref} can't be changed again: {why}", text=drawn
        )

    async def post_request_outcome(
        self,
        channel_id: str,
        agent_name: str,
        card: RequestCard,
        card_ref: str,
        thread_root_id: str | None,
    ) -> str:
        """The base's reply, after retitling the card's poll where it has one.

        A poll's outcome is said once, whichever way turns are drawn: the poll
        is marked settled, and that stored, before anything is sent, so that
        neither a restart nor a hand-over says it again; a mark that can't
        be stored raises `RichContentFailed`, nothing sent. The mark is taken
        back where nothing reached Zulip, for the reply to be sent again. A
        poll already settled, its record kept or not, has said its outcome,
        so it is not said again and the poll's own reference is returned.

        The retitle only changes how the poll reads: one Zulip refuses or
        never answers is logged and the reply sent all the same, but a rate
        limit is waited out with the reply."""
        try:
            return await self._say_outcome(
                channel_id, agent_name, card, card_ref, thread_root_id
            )
        except (_HoldLost, _StateNotSaved) as exc:
            raise RichContentFailed(
                f"Zulip poll {card_ref} could not be stored as settled, so the "
                f"outcome of request {card.reference.handle} is not said yet",
                text=self._outcome_line(channel_id, card),
            ) from exc

    async def _say_outcome(
        self,
        channel_id: str,
        agent_name: str,
        card: RequestCard,
        card_ref: str,
        thread_root_id: str | None,
    ) -> str:
        """`post_request_outcome`, with a settled mark that can't be stored
        raised as it is, nothing sent. A redraw (`update_rich`) lets it
        through to be tried again: as a `RichContentFailed`, the publisher
        would say under the card that it could not be updated."""
        poll = self._poll_records.get(card_ref)
        if poll is None and not self._settled_polls.get(card_ref):
            return await super().post_request_outcome(
                channel_id, agent_name, card, card_ref, thread_root_id
            )
        if poll is None or poll.get("settled"):
            logger.info(
                "The outcome of request %s was said under Zulip poll %s already",
                card.reference.handle,
                card_ref,
            )
            return card_ref
        poll["settled"] = True
        try:
            await self._save_state()
        except BaseException:
            poll["settled"] = False
            raise
        try:
            try:
                await self._settle_poll(card_ref, poll, card)
            except (ZulipError, httpx.HTTPError) as error:
                if isinstance(error, ZulipError) and throttled(error):
                    raise RichContentThrottled(
                        retry_after=error.retry_after or DEFAULT_RETRY_AFTER,
                        text=self._outcome_line(channel_id, card),
                    ) from error
                logger.warning(
                    "Zulip would not retitle poll %s with its outcome, so it "
                    "still reads as open above the reply: %s",
                    card_ref,
                    error,
                )
            return await super().post_request_outcome(
                channel_id, agent_name, card, card_ref, thread_root_id
            )
        except RichContentFailed:
            poll["settled"] = False
            try:
                await self._save_state()
            except (_HoldLost, _StateNotSaved) as exc:
                logger.warning(
                    "Zulip poll %s is open again, but that could not be saved: "
                    "once another process listens it reads as settled, and its "
                    "outcome is said only by typing",
                    card_ref,
                    exc_info=exc.__cause__,
                )
            raise

    def _outcome_line(self, channel_id: str, card: RequestCard) -> str:
        """The line the base's `post_request_outcome` says, for a failure to
        name what could not be shown."""
        responder = card.responder_external_id
        return request_record(
            card.request,
            card.reference,
            escape=self._rich_escape,
            limit=self.rich_fallback_limit(),
            markup=self.rich_markup(),
            responder=self.responder_label(channel_id, responder)
            if responder
            else None,
        )

    async def _labelled(
        self,
        agent_name: str,
        content: str,
        room_wide_mention: bool,
        speaker: AgentBot | None,
    ) -> str:
        """`content` as the agent says it: its name at the head, unless its
        own bot posts it (`speaker`), and a mass mention defused unless the
        post is meant for the whole room."""
        body = self._render_outbound(content)
        if not room_wide_mention:
            body = self.defuse_mass_mentions(body)
        if speaker is not None:
            return body
        agent = await self.agent_rendering(agent_name)
        separator = "\n\n" if ztext.starts_block(body) else " "
        return f"**{agent.body_label}:**{separator}{body}"

    async def _edit(self, message_ref: str, content: str) -> None:
        """Rewrite a message, cut visibly where it outgrows one message. An
        edit to what this process last wrote there is skipped: Zulip keeps
        every edit in the message's history, changed or not."""
        if self._last_edits.get(message_ref) == hash(content):
            return
        if not message_ref.isdigit():
            raise BridgeOperationError(
                f"{message_ref} is not a Zulip message id, so there is nothing to edit."
            )
        if len(content) > self._message_limit:
            logger.warning(
                "An edit to Zulip message %s is %d characters, over the %d one "
                "message holds; it is cut to fit",
                message_ref,
                len(content),
                self._message_limit,
            )
        await self._call_as(
            await self._author_of(message_ref),
            "PATCH",
            f"/api/v1/messages/{message_ref}",
            data={"content": ztext.fit_edit(content, self._message_limit)},
        )
        self._last_edits.put(message_ref, hash(content))

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        if not message_ref.isdigit():
            raise BridgeOperationError(
                f"{message_ref} is not a Zulip message id, so there is nothing to delete."
            )
        await self._call_as(
            await self._author_of(message_ref),
            "DELETE",
            f"/api/v1/messages/{message_ref}",
        )

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        """Typing in a direct chat. Channels show none: Zulip ties typing to a
        topic, which this call doesn't name."""
        user = _dm_user(channel_id)
        if user is None:
            return
        try:
            await self._call(
                "POST",
                "/api/v1/typing",
                data={
                    "op": "start" if is_typing else "stop",
                    "type": "direct",
                    "to": json.dumps([user]),
                },
            )
        except (ZulipError, httpx.HTTPError) as exc:
            logger.warning("Zulip did not show typing in %s: %s", channel_id, exc)

    async def notify_working(
        self, channel_id: str, agent_name: str, thread_root_id: str | None
    ) -> None:
        await self.send_typing(channel_id, agent_name, True)

    def rich_fallback_limit(self) -> int:
        return self._message_limit - _LABEL_ROOM

    def rich_fallback_text(self, content: RichContent) -> str:
        """A turn as its compact status (`turn_status`), not the transcript:
        the agent's reply reaches the topic as a message of its own. A card
        as the base draws it, with whoever answered it named as Zulip names
        them (`responder_label`).

        Whoever the post is for (`notify_external_id`, given on its first
        post only) is mentioned so that Zulip notifies them: at the head of a
        turn's status, and on a line of its own above a card."""
        if isinstance(content, TurnActivity):
            tail = f"\n{self.unnotified_notice()}" if content.notify_unreachable else ""
            return (
                turn_status(
                    content.items,
                    content.turn,
                    escape=self._rich_escape,
                    limit=max(1, self.rich_fallback_limit() - len(tail)),
                    markup=self.rich_markup(),
                    elapsed_seconds=content.elapsed_seconds,
                    mention=(
                        self._notifying_mention(content.notify_external_id)
                        if content.notify_external_id
                        else None
                    ),
                    error_summary=content.error_summary,
                    tool_detail=not content.detail_hidden,
                )
                + tail
            )
        lead = self._notify_lead(content)
        return (
            lead
            + render_request(
                content.request,
                content.reference,
                escape=self._rich_escape,
                limit=max(1, self.rich_fallback_limit() - len(lead)),
                markup=self.rich_markup(),
                responder=(
                    self._mention_label(content.responder_external_id)
                    if content.responder_external_id
                    else None
                ),
                unavailable_reason=content.unavailable_reason,
                control_label_limit=None,
                tick_menu=False,
            ).text
        )

    def _notify_lead(self, card: RequestCard) -> str:
        """The line above a card that mentions whoever it asks, or nothing."""
        mention = (
            self._notifying_mention(card.notify_external_id)
            if card.notify_external_id
            else None
        )
        return f"{mention}\n" if mention else ""

    def responder_label(self, channel_id: str, external_user_id: str) -> str | None:
        """ "you" in that person's own direct chat; elsewhere a silent mention,
        which links the person without notifying them again."""
        if channel_id == f"{_DM_PREFIX}{external_user_id}":
            return "you"
        return self._mention_label(external_user_id)

    def _mention_label(self, external_user_id: str) -> str | None:
        name = self._person_name(external_user_id)
        return f"@_**{name}|{external_user_id}**" if name else None

    def _notifying_mention(self, external_user_id: str) -> str | None:
        """A mention that notifies the person: by id alone, which Zulip shows
        with their name as it is now, whatever name this process last saw.
        Someone named this way is mentionable from then on
        (`_render_outbound`)."""
        if not external_user_id.isdigit():
            return None
        self._mentionable_ids.add(int(external_user_id))
        return f"@**|{external_user_id}**"

    # ── Direct chats ─────────────────────────────────────────────────────────

    def lobby_notice(self, command: str) -> str:
        """The hello in a person's direct chat with the bot, for a command
        that runs in no room. It can't tell a linked person from a stranger,
        so it covers both."""
        settings = (
            f"[link it in Switch]({self.gateway_public_url.rstrip('/')}"
            "/settings/messaging-apps)"
            if self.gateway_public_url
            else "link it in Switch, under Settings → Messaging apps"
        )
        return (
            "👋 Hi, I'm Switch. Write here and your switch-buddy answers. If this "
            f"Zulip account isn't linked to your Switch account yet, {settings} "
            "first."
        )

    @classmethod
    def link_code_instructions(
        cls, code: str, connection_config: Mapping[str, object]
    ) -> str:
        command = cls.typed_command("link-account", code, connection_config)
        return (
            f"Send `{command}` from that Zulip account to {_bot_named(connection_config)} "
            "in a direct message, not in a channel where everyone sees it."
        )

    @classmethod
    def unlink_account_instructions(
        cls, name: str, connection_config: Mapping[str, object]
    ) -> str:
        command = cls.typed_command("unlink-account", name, connection_config)
        return (
            f"send `{command}` from this account to {_bot_named(connection_config)} "
            "in a direct message"
        )

    def direct_prompt_unavailable(self) -> str | None:
        if self._dead is not None:
            return (
                "Switch's Zulip bot isn't working right now, so use the code instead."
            )
        return None

    async def send_direct_prompt(
        self, external_user_id: str, prompt: DirectPrompt
    ) -> str:
        """The prompt's words in a direct message from the Switch bot, then
        its buttons as a poll under them, where a vote is a tap. The poll is
        the prompt's message.

        A vote can't carry the prompt's token, so the process that hears it,
        which need not be this one, reads the poll back from Zulip
        (`_learned_prompt_poll`), and the press names the prompt by the
        numbers it offered (`prompt_offer_value`)."""
        if not external_user_id.isdigit():
            raise DirectMessageUnavailable(
                f"{external_user_id} is not a Zulip account, so use the code instead."
            )
        labels = [self._poll_text(label) for label in prompt.labels]
        if not all(polls.one_poll_line(label) for label in labels):
            raise DirectMessageUnavailable(
                "The choices don't fit a Zulip poll, so use the code instead."
            )
        to = json.dumps([int(external_user_id)])
        try:
            for part in self._parts(
                self._render_outbound(self.translate_outbound(prompt.text))
            ):
                await self._post_message(
                    {
                        "type": "direct",
                        "to": to,
                        "content": part,
                        "read_by_sender": "true",
                    },
                    None,
                )
            sent = await self._post_message(
                {
                    "type": "direct",
                    "to": to,
                    "content": polls.poll_content(polls.PROMPT_QUESTION, labels),
                    "read_by_sender": "true",
                },
                None,
            )
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                self._noticed(exc)
                raise
            raise DirectMessageUnavailable(
                f"Zulip wouldn't let Switch message this account ({exc.msg}), so "
                "use the code instead."
            ) from exc
        poll_ref = str(sent["id"])
        self._prompt_people.put(poll_ref, int(external_user_id))
        return poll_ref

    def direct_prompt_link(self, message_ref: str) -> str | None:
        """The prompt's poll in the person's conversation with the Switch bot."""
        person = self._prompt_people.get(message_ref)
        if person is None or not message_ref.isdigit():
            return None
        return f"{self._config.server_url}/#narrow/dm/{person}/near/{message_ref}"

    async def settle_direct_prompt(self, message_ref: str, text: str) -> None:
        """Retitle the poll as answered, and say under it what happened: a
        poll's options can't be taken away, and votes cast on it later are
        told it is no longer waiting. Best effort: the answer is recorded."""
        poll = self._poll_records.get(message_ref)
        person = _dm_user(str(poll["channel"])) if poll is not None else None
        if poll is None or person is None:
            logger.warning(
                "Cannot settle the Zulip link prompt %s: its poll is not "
                "remembered. It was answered: %s",
                message_ref,
                text,
            )
            return
        try:
            await self._call(
                "POST",
                "/api/v1/submessage",
                data=polls.retitle(
                    message_ref, polls.settled_question(poll["question"], "answered")
                ),
            )
        except (ZulipError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not retitle the Zulip link prompt %s as answered: %s",
                message_ref,
                exc,
            )
        await self._poll_settled(message_ref)
        try:
            for part in self._parts(
                self._render_outbound(self.translate_outbound(text))
            ):
                await self._post_message(
                    {
                        "type": "direct",
                        "to": json.dumps([person]),
                        "content": part,
                        "read_by_sender": "true",
                    },
                    None,
                )
        except (ZulipError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not tell Zulip user %s how their link prompt %s ended (%s). "
                "It was answered: %s",
                person,
                message_ref,
                exc,
                text,
            )

    async def notify_privately(
        self,
        *,
        channel_id: str,
        channel_name: str | None,
        user_id: str,
        content: str,
        thread_root_id: str | None,
    ) -> None:
        """A direct message to the person, naming and linking the conversation
        it is about. Zulip's refusal to reach them (a deactivated account) is
        `PrivateNoticeRefused`."""
        body = self._render_outbound(self.translate_outbound(content))
        if _dm_user(channel_id) is None:
            where = (
                ztext.channel_link(
                    channel_name, self._config.server_url, int(channel_id)
                )
                if channel_name
                else "a channel Switch is in"
            )
            if thread_root_id is not None and thread_root_id.isdigit():
                link = (
                    f"{self._config.server_url}/#narrow/channel/{channel_id}"
                    f"/near/{thread_root_id}"
                )
                where = f"{where} ([that conversation]({link}))"
            body = f"About your message in {where}:\n\n{body}"
        if not user_id.isdigit():
            raise PrivateNoticeRefused(f"{user_id} is not a Zulip user id")
        for part in self._parts(body):
            try:
                await self._post_message(
                    {
                        "type": "direct",
                        "to": json.dumps([int(user_id)]),
                        "content": part,
                        "read_by_sender": "true",
                    },
                    None,
                )
            except ZulipError as exc:
                if transient(exc) or dead_bot(exc):
                    self._noticed(exc)
                    raise
                raise PrivateNoticeRefused(exc.msg) from exc

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """By direct message, so only they hear their answer didn't land; in
        the card's thread where Zulip won't let the bot reach them."""
        try:
            await self.notify_privately(
                channel_id=channel_id,
                channel_name=await self._channel_name(channel_id),
                user_id=actor_ref,
                content=self.escape_label_for_body(text),
                thread_root_id=thread_ref,
            )
            return
        except Exception as exc:
            logger.warning(
                "Could not tell %s by direct message that their answer did not "
                "land (%s); saying it in the thread instead",
                actor_ref,
                exc,
            )
        await super().tell_actor(channel_id, actor_ref, actor_name, thread_ref, text)

    async def _channel_name(self, channel_id: str) -> str | None:
        if _dm_user(channel_id) is not None:
            return None
        try:
            return (await self._stream(int(channel_id))).name or None
        except (ZulipError, httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Could not name Zulip channel %s, so a private notice calls it "
                "a channel Switch is in: %s",
                channel_id,
                exc,
            )
            return None

    async def require_bindable_channel(self, channel_id: str) -> None:
        if channel_id.startswith(_DM_PREFIX):
            raise ChannelNotBindable(
                "A Zulip direct message is a person's chat with their "
                "switch-buddy, so a room can't be bound to it."
            )

    async def check_channel_usable(self, channel_id: str) -> None:
        """A channel Zulip has, not archived, with the bot subscribed: the bot
        hears only the channels it is in. The bot is not subscribed here,
        since its subscription brings the channel into Switch as a room of
        its own (`_on_subscription`), which would race the one being bound."""
        if not channel_id.isdigit():
            raise ChannelNotUsable(
                f"{channel_id!r} is not a Zulip channel id. A channel's id is "
                "the number in its link, after #narrow/channel/."
            )
        try:
            stream = await self._fetch_stream(int(channel_id))
            if stream.archived:
                raise ChannelNotUsable(
                    f"Zulip channel #{stream.name} is archived, so a room there "
                    "could not post. Unarchive it in Zulip first."
                )
            if self._bot_user_id is None:
                raise BridgeOperationError(
                    "Zulip has not confirmed the Switch bot yet, so whether it "
                    f"is in channel {channel_id} can't be checked. Try again in "
                    "a moment."
                )
            answer = await self._call(
                "GET", f"/api/v1/users/{self._bot_user_id}/subscriptions/{channel_id}"
            )
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                raise BridgeOperationError(
                    f"Zulip would not describe channel {channel_id}: {exc}"
                ) from exc
            raise ChannelNotUsable(
                f"Zulip has no channel {channel_id} the Switch bot can see: {exc.msg}"
            ) from exc
        except httpx.HTTPError as exc:
            raise BridgeOperationError(
                f"Zulip would not describe channel {channel_id}: {exc}"
            ) from exc
        if not answer.get("is_subscribed"):
            raise ChannelNotUsable(
                f"The Switch bot isn't subscribed to Zulip channel #{stream.name}, "
                "so a room there would hear nothing. Subscribe the bot to the "
                "channel in Zulip, which brings it into Switch as a room."
            )

    # ── Channels ─────────────────────────────────────────────────────────────

    @classmethod
    def channel_name_for(cls, room_name: str) -> str:
        """The room's name as Zulip keeps a channel's: stripped, and cut with
        an ellipsis to the 60 characters Zulip allows."""
        return ztext.cut(room_name.strip(), _CHANNEL_NAME_LIMIT)

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        """A new channel, never an existing one of the same name: subscribing
        to a name Zulip already has, an archived channel's too, would join
        that channel instead. A name or description longer than Zulip allows
        is cut with an ellipsis (`channel_name_for`).

        The bot's subscription to the new channel is not reported as the bot
        added to it (`_not_news`): the channel is the room's being made."""
        channel_name = self.channel_name_for(name)
        description = ztext.cut(
            " ".join(topic.splitlines()).strip(), _CHANNEL_DESCRIPTION_LIMIT
        )
        try:
            await self._call(
                "GET", "/api/v1/get_stream_id", params={"stream": channel_name}
            )
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                raise
        else:
            raise BridgeOperationError(
                f"Zulip already has a channel named {channel_name!r}. Pick another name, "
                "or connect the room to that channel instead."
            )
        await self._refuse_archived_name(channel_name)
        key = channel_name.lower()
        self._creating.add(key)
        try:
            try:
                await self._call(
                    "POST",
                    "/api/v1/users/me/subscriptions",
                    data={
                        "subscriptions": json.dumps(
                            [{"name": channel_name, "description": description}]
                        ),
                        "invite_only": json.dumps(channel_type == "channel_private"),
                    },
                )
            except ZulipError as exc:
                raise BridgeOperationError(
                    f"Zulip would not create the channel {channel_name!r}: {exc.msg}"
                ) from exc
            stream_id = await self._created_stream_id(channel_name)
            self._self_subscribed.add(stream_id)
            if self._subscribed is not None:
                self._subscribed.add(stream_id)
        finally:
            self._creating.discard(key)
        return CreatedChannel(id=str(stream_id), name=channel_name)

    async def _refuse_archived_name(self, name: str) -> None:
        """Refuse a name an archived channel has: Zulip keeps it, and a
        subscription to the name would subscribe the bot to that channel."""
        try:
            answer = await self._call(
                "GET", "/api/v1/streams", params={"exclude_archived": "false"}
            )
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                raise
            raise BridgeOperationError(
                f"Zulip would not list its channels, so whether {name!r} is free "
                f"can't be told: {exc.msg}"
            ) from exc
        key = name.lower()
        for stream in answer.get("streams", []):
            if stream.get("is_archived") and str(stream.get("name", "")).lower() == key:
                raise BridgeOperationError(
                    f"Zulip has an archived channel named {name!r}, and keeps its "
                    "name. Pick another name, or unarchive that channel in Zulip "
                    "and connect the room to it."
                )

    async def _created_stream_id(self, name: str) -> int:
        """The id of the channel named `name` the bot has just made, asked
        again where Zulip could not be reached."""
        tries = 1
        while True:
            try:
                found = await self._call(
                    "GET", "/api/v1/get_stream_id", params={"stream": name}
                )
                return int(found["stream_id"])
            except (ZulipError, httpx.HTTPError) as exc:
                passing = not isinstance(exc, ZulipError) or transient(exc)
                if not passing or tries >= _CREATED_LOOKUP_TRIES:
                    raise BridgeOperationError(
                        f"Zulip made the channel {name!r} but would not say which "
                        f"channel it is: {exc}. Connect the room to that channel "
                        "instead."
                    ) from exc
                logger.warning(
                    "Zulip made channel %r but could not be asked its id, "
                    "asking again: %s",
                    name,
                    exc,
                )
            tries += 1
            await asyncio.sleep(self.retry_seconds)

    async def retire_channel(self, external_channel_id: str) -> RetireOutcome:
        """Unsubscribe the bot from the channel, which stays with its people."""
        try:
            stream = await self._fetch_stream(int(external_channel_id))
            await self._call(
                "DELETE",
                "/api/v1/users/me/subscriptions",
                params={"subscriptions": json.dumps([stream.name])},
            )
        except (ZulipError, httpx.HTTPError, ValueError) as exc:
            return RetireOutcome.failed(
                f"Zulip did not let the bot leave the channel: {exc}"
            )
        return RetireOutcome(outcome="left")

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        if channel_id.startswith(_DM_PREFIX):
            return "lobby"
        stream = await self._fetch_stream(int(channel_id))
        return "channel_private" if stream.private else "channel_public"

    async def _fetch_stream(self, stream_id: int) -> _Stream:
        answer = await self._call("GET", f"/api/v1/streams/{stream_id}")
        found = answer["stream"]
        stream = _Stream(
            name=str(found.get("name") or ""),
            private=bool(found.get("invite_only")),
            archived=bool(found.get("is_archived")),
            topics_policy=str(found.get("topics_policy") or "inherit"),
        )
        self._streams[stream_id] = (stream, time.monotonic())
        return stream

    async def _name_now(self, stream_id: int) -> str:
        """A channel's name as Zulip has it now, to subscribe by: Zulip
        subscribes by name alone, and makes a new channel of a name no channel
        has, such as one renamed since it was read."""
        return (await self._fetch_stream(stream_id)).name

    async def _stream(self, stream_id: int) -> _Stream:
        """A channel's settings, trusted for a few minutes."""
        cached = self._streams.get(stream_id)
        if cached is not None and time.monotonic() - cached[1] < _STREAM_TTL_SECONDS:
            return cached[0]
        return await self._fetch_stream(stream_id)

    async def channel_deeplink(self, external_channel_id: str) -> str | None:
        """The channel, or the direct chat, in Zulip on the web: Zulip has no
        app-link scheme, and its apps open these.

        A direct chat's link names both people, the bot and the person, as
        Zulip's own links do: Zulip leaves out whoever opens a link, so one
        naming the person alone opens their notes to themselves. None until
        Zulip has confirmed the bot."""
        user = _dm_user(external_channel_id)
        if user is not None:
            if self._bot_user_id is None:
                return None
            people = ",".join(str(i) for i in sorted({user, self._bot_user_id}))
            return f"{self._config.server_url}/#narrow/dm/{people}-dm"
        if not external_channel_id.isdigit():
            return None
        return f"{self._config.server_url}/#narrow/channel/{quote(external_channel_id)}"

    async def home_deeplink(self) -> str | None:
        return self._config.server_url

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        """Add the agents' own bots to the channel, so its members show them
        and they can post there. Agents without one speak through the Switch
        bot, already in it. One Zulip refuses is logged and asked for again
        before the agent's next post there (`_speaker`)."""
        if self._agent_bots is None or _dm_user(channel_id) is not None:
            return
        bots = [
            bot
            for name in agent_names
            if (bot := self._agent_bots.of_agent(name)) is not None
        ]
        if not bots:
            return
        try:
            await self._add_bots(int(channel_id), [bot.user_id for bot in bots])
        except (ZulipError, httpx.HTTPError) as exc:
            logger.warning(
                "Zulip would not add the bots of agents %s to channel %s; each "
                "is asked for again before its agent's next post there: %s",
                ", ".join(bot.agent_name for bot in bots),
                channel_id,
                exc,
            )

    async def _add_bots(self, stream_id: int, user_ids: list[int]) -> None:
        """Subscribe agents' bots to a channel, as the Switch bot: a member of
        the channel may add others to it unless an admin said otherwise."""
        await self._call(
            "POST",
            "/api/v1/users/me/subscriptions",
            data={
                "subscriptions": json.dumps(
                    [{"name": await self._name_now(stream_id)}]
                ),
                "principals": json.dumps(user_ids),
            },
        )
        self._bot_channels.update((user_id, stream_id) for user_id in user_ids)

    async def add_users_to_channel(
        self,
        channel_id: str,
        user_names: list[str],
        user_external_ids: list[str],
    ) -> list[str]:
        stream = await self._fetch_stream(int(channel_id))
        left_out: list[str] = []
        for external_id in user_external_ids:
            try:
                await self._call(
                    "POST",
                    "/api/v1/users/me/subscriptions",
                    data={
                        "subscriptions": json.dumps([{"name": stream.name}]),
                        "principals": json.dumps([int(external_id)]),
                    },
                )
            except (ZulipError, httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    "Could not add Zulip user %s to a channel: %s", external_id, exc
                )
                left_out.append(external_id)
        return left_out

    async def list_channel_members(
        self, channel_id: str, *, known_people: Collection[str] = ()
    ) -> ChannelMembers | None:
        """The channel's people, by Zulip user id: bots and the bot itself
        left out. None for a direct chat."""
        if _dm_user(channel_id) is not None:
            return None
        answer = await self._call("GET", f"/api/v1/streams/{channel_id}/members")
        if not self._people_loaded:
            await self._load_people()
        members: dict[str, str] = {}
        for raw in answer.get("subscribers", []):
            user_id = int(raw)
            if user_id == self._bot_user_id:
                continue
            person = await self._person(user_id)
            if not person.is_bot:
                members[str(user_id)] = person.name
        return ChannelMembers(members=members, complete=True)

    def can_list_channel_members(
        self, channel_id: str, channel_type: str | None
    ) -> bool:
        return not channel_id.startswith(_DM_PREFIX)

    async def search_directory_users(self, query: str) -> list[DirectoryUser]:
        """The organization's people whose name contains `query`, ignoring
        case. Zulip hides people's addresses from a bot, so none is offered."""
        term = query.strip().casefold()
        if not term:
            return []
        try:
            answer = await self._call("GET", "/api/v1/users")
        except ZulipError as exc:
            raise BridgeOperationError(
                f"Zulip would not list its members: {exc.msg}"
            ) from exc
        found = [
            DirectoryUser(
                external_user_id=str(member["user_id"]),
                username=str(member["full_name"]),
                display_name=str(member["full_name"]),
                email=None,
            )
            for member in answer["members"]
            if not member["is_bot"]
            and member["is_active"]
            and term in str(member["full_name"]).casefold()
        ]
        return sorted(found, key=lambda user: user.display_name.casefold())

    # ── Agent bots ───────────────────────────────────────────────────────────

    async def _names_unique(self) -> bool:
        """Whether the organization requires unique names, asked of Zulip: a
        copy that doesn't hold the bridge hears no change to it."""
        registered = await self._call(
            "POST",
            "/api/v1/register",
            data={
                "event_types": json.dumps(["realm"]),
                "fetch_event_types": json.dumps(["realm"]),
                "client_capabilities": json.dumps(setup.CLIENT_CAPABILITIES),
            },
        )
        queue_id = registered.get("queue_id")
        if isinstance(queue_id, str):
            await self._call("DELETE", "/api/v1/events", params={"queue_id": queue_id})
        return bool(registered.get("realm_require_unique_names", False))

    async def create_agent_identity(self, agent: AgentIdentity) -> None:
        """Give the agent a Zulip bot of its own, named and pictured as the
        agent, made with the connection's owner account. Without an owner
        there is nothing to make: the agent posts through the Switch bot. A
        copy that doesn't hold the bridge makes none, and looks for the bot
        the holder makes."""
        if self._agent_bots is None:
            return
        if self._known_agents is not None:
            self._known_agents = [
                a for a in self._known_agents if a.agent_id != agent.agent_id
            ] + [agent]
        if not self._listening:
            if self._known_agents is not None:
                await self._learn_agent_bots(self._known_agents)
            return
        try:
            await self._keep_agent_bot(agent, self._agent_bots.rosters())
        finally:
            await self._save_agent_bots()

    async def rename_agent_identity(self, old_name: str, agent: AgentIdentity) -> None:
        """The same bot, renamed: it is the agent's by the agent's id, so it
        keeps its channels and its posts."""
        await self.create_agent_identity(agent)

    async def update_agent_identity(self, agent: AgentIdentity) -> None:
        """The bot shows the agent's display name."""
        await self.create_agent_identity(agent)

    async def remove_agent_identity(self, agent: AgentIdentity) -> None:
        """Deactivate the agent's bot. Its posts stay, under its name, and a
        Zulip admin can reactivate it. A copy that doesn't hold the bridge
        only stops posting as it."""
        if self._agent_bots is None:
            return
        async with self._identities_lock:
            if self._known_agents is not None:
                self._known_agents = [
                    a for a in self._known_agents if a.agent_id != agent.agent_id
                ]
            if not self._listening:
                await self._agent_bots.forget(agent.agent_id)
                self._learn_agent_mentions()
                return
            await self._agent_bots.retire(agent.agent_id)
            self._learn_agent_mentions()
            self._agent_pictures.pop(agent.agent_id, None)
            self._kept_agent_bots.discard(agent.agent_id)
            await self._save_agent_bots()

    async def learn_agent_identities(self, agents: Sequence[AgentIdentity]) -> None:
        """Know the agents' bots, to post as them from a process that does not
        hold the bridge, making and changing none."""
        if self._agent_bots is not None:
            async with self._identities_lock:
                self._known_agents = list(agents)
                await self._learn_agent_bots(agents)
                self._agent_bots_problem = None
                self._agent_bots_reported = None

    async def sync_agent_identities(
        self, agents: Sequence[AgentIdentity]
    ) -> list[tuple[str, BaseException]]:
        """Bring every agent's bot in line: made, renamed and pictured as the
        agent, once the agent bots owner is still one the setup check would
        take. A bot that can't be is that agent's failure, and the agent
        posts through the Switch bot with its name in bold. The bots this
        connection kept for agents not among `agents` are deactivated; any
        other bot the owner made is left alone, as another Switch sharing
        the owner account may post as it."""
        if self._agent_bots is None:
            return []
        async with self._identities_lock:
            return await self._sync_agent_identities(agents)

    async def _sync_agent_identities(
        self, agents: Sequence[AgentIdentity]
    ) -> list[tuple[str, BaseException]]:
        assert self._agent_bots is not None
        self._known_agents = list(agents)
        kept = set(self._kept_agent_bots)
        wait = self.agent_bots_retry_seconds
        try:
            leftovers = await self._learn_agent_bots(agents)
        except Exception as exc:
            self._agent_bots_retry_at = time.monotonic() + max(wait, _retry_after(exc))
            return [(agent.name, exc) for agent in agents]
        self._agent_bots_problem = None
        roster = self._agent_bots.rosters()
        failures: list[tuple[str, BaseException]] = []
        for agent in agents:
            try:
                await self._keep_agent_bot(agent, roster)
            except Exception as exc:
                await self._agent_bot_failed(exc)
                failures.append((agent.name, exc))
                wait = max(wait, _retry_after(exc))
        retired = await self._retire_gone_bots(
            kept - {agent.agent_id for agent in agents}
        )
        if failures or not retired or self._agent_bots_problem is not None:
            self._agent_bots_retry_at = time.monotonic() + wait
        else:
            self._agent_bots_retry_at = None
        if self._agent_bots_problem is None:
            self._agent_bots_reported = None
        if leftovers != self._leftover_bots:
            self._leftover_bots = leftovers
            if leftovers:
                logger.info(
                    "%d Zulip bots the agent bots owner made are no agent's of "
                    "this Switch; they are left as they are",
                    leftovers,
                )
        await self._save_agent_bots()
        return failures

    async def _check_agent_bots_owner(self) -> None:
        """Hold the agent bots owner to the rule the setup check holds it to
        (`setup.owner_refusal`): its role or the Switch bot's owner may have
        changed since. An owner no longer allowed is the connection's
        attention, and every agent posts through the Switch bot until it is."""
        assert self._agent_bots is not None
        try:
            me = await self._agent_bots.owner_account()
        except ZulipError as exc:
            if not transient(exc):
                await self._owner_refused(exc)
            raise
        refusal = setup.owner_refusal(me, await self._call("GET", "/api/v1/users/me"))
        if refusal is None:
            return
        self._agent_bots_attention(
            f"{refusal} Until then every agent posts through the Switch bot."
        )
        await self._agent_bots.forget_all()
        self._learn_agent_mentions()
        raise BridgeCredentialError(refusal)

    async def _learn_agent_bots(self, agents: Sequence[AgentIdentity]) -> int:
        """`AgentBots.learn`, once the owner passes `_check_agent_bots_owner`,
        with a refusal of the owner account kept as the connection's
        attention until the owner works again."""
        assert self._agent_bots is not None
        await self._check_agent_bots_owner()
        try:
            leftovers = await self._agent_bots.learn(agents)
        except ZulipError as exc:
            if not transient(exc):
                await self._owner_refused(exc)
            raise
        owner_id = self._agent_bots.owner_id
        if owner_id is not None and owner_id not in self._agent_bots_owners:
            self._agent_bots_owners = [*self._agent_bots_owners, owner_id][
                -_OWNERS_KEPT:
            ]
        self._learned_at = time.monotonic()
        self._learn_agent_mentions()
        return leftovers

    async def _relearn_agent_bots(self) -> bool:
        """Look for the agents' bots again, for want of one, at most once
        every `relearn_seconds`; True where it looked. A copy that doesn't
        hold the bridge hears of a bot the holder made only when the agents
        next change, and a message for it can come first."""
        if self._agent_bots is None or self._known_agents is None:
            return False
        now = time.monotonic()
        if (
            self._relearned_at is not None
            and now - self._relearned_at < self.relearn_seconds
        ):
            return False
        self._relearned_at = now
        try:
            await self._learn_agent_bots(self._known_agents)
        except (
            ZulipError,
            httpx.HTTPError,
            OutboundURLRefused,
            BridgeCredentialError,
        ) as exc:
            logger.warning("Could not look for the agents' Zulip bots again: %s", exc)
            return False
        return True

    async def _retry_agent_bots(self) -> None:
        """Bring the agents' bots in line again once it is time to
        (`_agent_bots_retry_at`): every `agent_bots_retry_seconds` while an
        agent is without its bot, or later where Zulip asked to wait."""
        if self._agent_bots is None:
            return
        async with self._identities_lock:
            # The agents as they are once nothing else is changing them.
            if (
                self._known_agents is None
                or self._agent_bots_retry_at is None
                or time.monotonic() < self._agent_bots_retry_at
            ):
                return
            await self._sync_agent_identities(self._known_agents)

    async def _retire_gone_bots(self, gone: set[str]) -> bool:
        """Deactivate the bots this connection kept for the agents `gone`,
        whichever process saw them go; False where Zulip wouldn't deactivate
        one, which is tried again at the next sync."""
        assert self._agent_bots is not None
        retired = True
        for agent_id in sorted(gone):
            try:
                await self._agent_bots.retire(agent_id)
            except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
                logger.warning(
                    "Could not deactivate the Zulip bot of deleted agent %s; "
                    "tried again at the next sync: %s",
                    agent_id,
                    exc,
                )
                retired = False
                continue
            self._kept_agent_bots.discard(agent_id)
            self._agent_pictures.pop(agent_id, None)
        return retired

    async def _agent_bot_failed(self, exc: BaseException) -> None:
        """What one agent's bot failing says of the connection, kept as its
        attention."""
        if isinstance(exc, AgentBotElsewhere) and exc.earlier_owner:
            self._agent_bots_attention(
                "Some agents' Zulip bots still belong to "
                f"{exc.owner_name or 'an earlier agent bots owner'}, who was this "
                "connection's agent bots owner before, so those agents post "
                "through the Switch bot. Set an organization admin as the agent "
                "bots owner and Switch moves the bots over, or a Zulip admin can "
                "give them to the owner (Organization settings, then Bots)."
            )
        elif isinstance(exc, AgentBotElsewhere):
            who = exc.owner_name or "accounts Switch didn't make"
            self._agent_bots_attention(
                f"Some agents' Zulip bots belong to {who}, not to the agent "
                "bots owner set on this connection, so those agents post "
                "through the Switch bot. A Zulip admin can give the bots to "
                "the owner (Organization settings, then Bots)"
                + (
                    f", or set {exc.owner_name} as the agent bots owner again."
                    if exc.owner_name
                    else "."
                )
            )
        elif isinstance(exc, ZulipError) and _owner_cannot(exc):
            await self._owner_refused(exc)

    async def _owner_refused(self, exc: ZulipError) -> None:
        """The owner account refused: kept as the connection's attention, and
        every agent posts through the Switch bot until the owner works again,
        whatever bots it knew."""
        assert self._agent_bots is not None
        self._agent_bots_attention(
            "Switch can't make or find the agents' Zulip bots with the agent "
            f"bots owner account (Zulip said: {exc.msg}), so every agent posts "
            "through the Switch bot with its name in bold. Check the owner's "
            "email and API key in the connection's settings: the account must "
            "be a person allowed to create bots."
        )
        await self._agent_bots.forget_all()
        self._learn_agent_mentions()

    def _agent_bots_attention(self, problem: str) -> None:
        if problem != self._agent_bots_reported:
            logger.error(problem)
            self._agent_bots_reported = problem
        self._agent_bots_problem = problem
        if self._agent_bots_retry_at is None:
            self._agent_bots_retry_at = time.monotonic() + self.agent_bots_retry_seconds

    async def _keep_agent_bot(
        self, agent: AgentIdentity, roster: Callable[[], Awaitable[Roster]]
    ) -> None:
        assert self._agent_bots is not None
        try:
            bot = await self._agent_bots.ensure(agent, roster)
        finally:
            self._learn_agent_mentions()
        self._kept_agent_bots.add(agent.agent_id)
        await self._keep_picture(agent, bot)

    async def _keep_picture(self, agent: AgentIdentity, bot: AgentBot) -> None:
        """Give the bot the agent's icon, where it changed since it was last
        given one. An icon that can't be had, or that Zulip won't take,
        leaves the bot's picture as it is, said in the log: the bot works
        without it."""
        assert self._agent_bots is not None
        url = await self.agent_icon_url(agent.name)
        if url is None or self._agent_pictures.get(agent.agent_id) == url:
            return
        try:
            image = await fetch_agent_icon(url, self.outbound_policy)
        except (httpx.HTTPError, OutboundURLRefused) as exc:
            logger.warning(
                "Could not fetch the icon of agent %s (%s), so its Zulip bot "
                "keeps the picture it has",
                agent.name,
                exc,
            )
            return
        if image is None:
            logger.warning(
                "The icon of agent %s is over %d bytes, so its Zulip bot keeps "
                "the picture it has",
                agent.name,
                MAX_AGENT_ICON_BYTES,
            )
            return
        try:
            await self._agent_bots.set_picture(bot, image)
        except ZulipError as exc:
            if transient(exc) or dead_bot(exc):
                raise
            logger.warning(
                "Zulip would not take the icon of agent %s as its bot's picture "
                "(%s), so the bot keeps the picture it has until the icon changes",
                agent.name,
                exc.msg,
            )
        self._agent_pictures[agent.agent_id] = url

    async def _save_agent_bots(self) -> None:
        """Store the icons the agents' bots were given and which agents'
        bots this connection keeps, where they changed."""
        if (
            self.adapter_state.get("agent_pictures", {}) == self._agent_pictures
            and self.adapter_state.get("agent_bots", [])
            == sorted(self._kept_agent_bots)
            and self.adapter_state.get("agent_bots_owners", [])
            == self._agent_bots_owners
        ):
            return
        try:
            await self._save_state()
        except (_HoldLost, _StateNotSaved) as exc:
            logger.warning(
                "The agents' Zulip bots and the icons they were given could "
                "not be saved, so the icons are uploaded again on the next "
                "start and a bot of an agent deleted meanwhile is not "
                "deactivated",
                exc_info=exc.__cause__,
            )

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        """None: agents are not members of a channel, only the bot is."""
        return []

    # ── Markup ───────────────────────────────────────────────────────────────

    def _render_outbound(self, content: str) -> str:
        """Switch Markdown is Zulip's Markdown for everything Switch writes,
        except a mention.

        Any `@**Name**` or `@*group*` but the bot's own came from somewhere
        else, text an agent echoed, and is shown as written without notifying
        anyone. A person Switch knows here (`prime_mention_targets`, or one
        a post was for, `_notifying_mention`) is mentioned so they are
        notified: their mention by id stays one, and an `@Full Name` naming
        them, outside quotes and code, becomes one. So does an agent's
        `@name` where the agent has a bot of its own, which shows as a link
        to it as a person's mention does."""
        defused = self._defused(
            content, lambda user_id: user_id in self._mentionable_ids
        )
        if not self._mentionable and not self._agent_mentions:
            return defused
        if self._mention_pattern is None:
            spellings = {key: set(ways) for key, ways in self._spellings.items()}
            for key, (_, ways) in self._agent_mentions.items():
                spellings.setdefault(key, set()).update(ways)
            self._mention_pattern = ztext.people_pattern(spellings)
        return ztext.mention_people(defused, self._mention_pattern, self._named)

    def _defused(self, content: str, kept: Callable[[int], bool]) -> str:
        """`content` with every `@**Name**` and `@*group*` but the bot's own,
        and a mention by id alone of someone `kept`, shown as written without
        notifying anyone."""
        own = self.render_app_mention(self._bot_name) if self._bot_name else ""
        return ztext.defuse_mentions(content, own, kept)

    def _named(self, name: str) -> str | None:
        """The notifying mention of the agent, or else the one person, Switch
        knows by `name`: an agent is addressed by its name in Switch, so its
        `@name` is the agent's whoever else shares it."""
        agent = self._agent_mentions.get(name)
        user_id = agent[0] if agent is not None else self._mentionable.get(name)
        return self._notifying_mention(str(user_id)) if user_id is not None else None

    def _learn_agent_mentions(self) -> None:
        """Know each agent with a bot of its own by its name and its bot's,
        for `_render_outbound` and `translate_inbound`."""
        mentions: dict[str, tuple[int, set[str]]] = {}
        bots = self._agent_bots.bots() if self._agent_bots is not None else []
        for spelling, user_id in [(bot.agent_name, bot.user_id) for bot in bots] + [
            (bot.full_name, bot.user_id) for bot in bots
        ]:
            written = spelling.strip()
            key = written.casefold()
            if not key or mentions.get(key, (user_id, set()))[0] != user_id:
                continue
            mentions.setdefault(key, (user_id, set()))[1].add(written)
            self._mentionable_ids.add(user_id)
        if mentions != self._agent_mentions:
            self._agent_mentions = mentions
            self._mention_pattern = None

    def prime_mention_targets(self, targets: dict[str, str]) -> None:
        """Learn whom an `@Full Name` names: core's people on this bridge, by
        their Zulip name and user id. A name two people share names neither."""
        for name, external_id in targets.items():
            spelling = name.strip()
            key = spelling.casefold()
            if not key or not external_id.isdigit():
                continue
            user_id = int(external_id)
            self._mentionable_ids.add(user_id)
            known = self._mentionable.get(key, user_id)
            self._mentionable[key] = user_id if known == user_id else None
            self._spellings.setdefault(key, set()).add(spelling)
            self._mention_pattern = None

    def translate_inbound(self, raw_message: str) -> str:
        return ztext.translate_inbound(raw_message, self._mention_target)

    def _mention_target(self, name: str, user_id: int | None, silent: bool) -> str:
        """What a Zulip mention reads as in Switch: an agent's bot, by its id
        or its name, as the agent's `@name`, but a silent mention of it
        (`@_**…**`, as a quote of its post starts) as its name alone, which
        addresses nobody; anyone else as `@` and the name the mention was
        written with, or for one by id alone the name Switch knows."""
        if self._agent_bots is not None:
            if user_id is not None:
                bot = self._agent_bots.of_user(user_id)
            else:
                agent = self._agent_mentions.get(name.strip().casefold())
                bot = self._agent_bots.of_user(agent[0]) if agent else None
            if bot is not None:
                return bot.agent_name if silent else f"@{bot.agent_name}"
        if not name.strip() and user_id is not None:
            return f"@{self._known_name(user_id)}"
        return f"@{name}"

    def _known_name(self, user_id: int) -> str:
        """The name a mention by id alone reads as where Zulip doesn't draw
        it, as in a topic or in Switch: an agent's bot as the agent, anyone
        else by the name Switch last saw them under."""
        bot = self._agent_bots.of_user(user_id) if self._agent_bots else None
        if bot is not None:
            return bot.agent_name
        person = self._people.get(user_id)
        if person is not None and person.name.strip():
            return person.name.strip()
        spellings = sorted(
            spelling
            for key, known in self._mentionable.items()
            if known == user_id
            for spelling in self._spellings.get(key, ())
        )
        if spellings:
            return spellings[0]
        logger.warning(
            "Zulip user %s is mentioned by id, but Switch knows no name for them",
            user_id,
        )
        return "someone"

    def render_app_mention(self, token: str) -> str:
        """The bot as Zulip writes a mention of it."""
        return f"@**{token}**"

    def defuse_mass_mentions(self, text: str) -> str:
        return ztext.defuse_mass_mentions(text)

    async def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if self._http is None:
            raise RuntimeError("The Zulip adapter called its API before it started")
        if (
            self._catching_up is not None
            and self._catching_up is asyncio.current_task()
        ):
            await self._pace()
        return await call(self._http, method, path, **kwargs)


def _another_server(current: object, changed: object) -> bool:
    """Whether the server address `changed` is another origin than
    `current` once both are made canonical, as the bot's claim names it
    (`_bot_claim`). An address that is no origin at all is left to the
    config's own validation, which refuses it; a stored one that is none
    cannot be shown to be the same server, so it counts as another."""
    try:
        wanted = canonical_origin(str(changed))
    except ValueError:
        return False
    try:
        return wanted != canonical_origin(str(current))
    except ValueError:
        return True


def _same(value: object) -> str:
    return str(value or "").strip().rstrip("/").lower()


def _bot_named(connection_config: Mapping[str, object]) -> str:
    email = connection_config.get("bot_email")
    if isinstance(email, str) and email.strip():
        return f"the Switch bot ({email.strip()})"
    return "the Switch bot"

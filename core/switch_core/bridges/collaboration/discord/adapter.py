from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterator,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal
from urllib.parse import urlsplit

import aiohttp
import discord
import httpx
from discord import app_commands
from discord.http import Route
from pydantic import ConfigDict, Field, SecretStr, model_validator
from pydantic.json_schema import SkipJsonSchema

from switch_core.agent_secrets.forms import ANSWER_ACTION
from switch_core.bridges.agent.commands import COMMANDS_BY_NAME, HELP_HEADING
from switch_core.bridges.agent.commands import Command as InRoomCommand
from switch_core.bridges.collaboration.adapter import (
    ActivityMark,
    ActivityMarkRefused,
    ActivitySnapshot,
    AgentIdentity,
    CardRejectedError,
    ChannelNotBindable,
    MessagePartlySent,
    PlatformAdapter,
    PrivateNoticeRefused,
    RemovalFailed,
    RequestCard,
    RichContent,
    RichContentFailed,
    RichContentThrottled,
    ThreadUnavailable,
    TurnActivity,
)
from switch_core.bridges.collaboration.discord.chunking import (
    MAX_MESSAGE,
    chunk_message,
)
from switch_core.bridges.collaboration.discord.connection import (
    DiscordConnection,
)
from switch_core.bridges.collaboration.discord.members import (
    GuildChangeBatcher,
    GuildMemberChange,
    PermissionChangeBatcher,
)
from switch_core.bridges.collaboration.discord.slash import (
    SlashArgError,
    agent_choices,
    build_app_commands,
    build_message_commands,
    reassemble_args,
    slash_form,
    slash_forms_in,
)
from switch_core.bridges.collaboration.discord.ui_embeds import (
    settled_notice,
    ui_spec_to_message,
)
from switch_core.bridges.collaboration.inbound_files import read_capped
from switch_core.bridges.collaboration.models import (
    Attachment,
    BridgeConnectionConfig,
    BridgeCredentialError,
    BridgeErrorKind,
    BridgeOperationError,
    ChannelMembers,
    ChannelNotUsable,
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
    InboundSecretAnswer,
    InboundUserJoin,
    InboundUserLeave,
    PendingFile,
    PrivateNoticeDelivery,
    RetireOutcome,
    SecretForm,
    error_kind_for_status,
)
from switch_core.bridges.collaboration.session.renderers import (
    INTERRUPT_ACTION,
    INTERRUPT_LABEL,
    INTERRUPT_QUEUED_NOTE,
    OPTION_PRESS_PREFIX,
    PICKS_ACTION,
    Control,
    Drawn,
    numbered_label,
    offered_controls,
    offered_picks,
    option_press_id,
    parse_option_press_id,
    position_action,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    ACTIVITY_AUDIENCE_UNKNOWN,
    ACTIVITY_FAILED,
    ACTIVITY_GONE,
    ACTIVITY_NOT_A_MEMBER,
    ACTIVITY_UNREADABLE,
    activity_log,
    render_request,
    request_record,
    turn_line,
    turn_status,
)
from switch_core.chat_account_links import ACCOUNT_COMMANDS
from switch_core.clients.mentions import sub_outside_inline_code
from switch_core.outbound import OutboundPolicy
from switch_core.room_wide_mention import (
    CODE_AND_URLS,
    defuse_mass_mention_words_in_prose,
)
from switch_core.sessions.contract import TURN_ENDED
from switch_core.ui_spec import UI_ACTION_PREFIX, UISpec, parse_button_press_id

logger = logging.getLogger(__name__)

# Where Discord serves a message's files from.
_DISCORD_FILE_DOMAINS = ("discordapp.com", "discordapp.net")
_DISCORD_FILE_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def _is_discord_file_url(url: str) -> bool:
    if "\\" in url or any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    raw_host = (parts.hostname or "").lower()
    host = raw_host.rstrip(".")
    if (
        parts.scheme != "https"
        or not host
        or raw_host.startswith(".")
        or ".." in raw_host
        or port not in (None, 443)
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
        or not _DISCORD_FILE_HOST_RE.fullmatch(host)
    ):
        return False
    return any(
        host == domain or host.endswith(f".{domain}")
        for domain in _DISCORD_FILE_DOMAINS
    )


# Webhook minted by the bridge in each channel it posts to; agents share it
# via per-message username/avatar overrides.
_WEBHOOK_NAME = "Switch Bridge"

# A second webhook in the same channels, carrying session publications and
# nothing else, so that one of ours can be told apart from an agent's own words
# when the only record left to read is the channel history.
_PUBLICATION_WEBHOOK_NAME = "Switch Sessions"

# Message types we treat as real posts: plain messages and replies. Everything
# else (pins, joins, boosts, thread starters, …) is skipped. Module-level so the
# shared Gateway client can drop them before it spends a tenant resolution on
# them, and the per-guild adapter drops the same set again on its own path.
ALLOWED_MESSAGE_TYPES = frozenset(
    {discord.MessageType.default, discord.MessageType.reply}
)

# The one shared Gateway connection, as owned work (`ownership.py`): it runs
# in one switch-core process, and every shared-delivery bridge is held beside
# it (`DiscordAdapter.held_with`), since the events it receives reach a bridge
# in-process. One key, for the deployment's one Discord app.
DISCORD_GATEWAY = "discord-gateway"
DISCORD_GATEWAY_KEY = "app"

# Put on the message an agent is working on for as long as its turn lasts.
_REACTION: dict[ActivityMark, str] = {
    "working": "👀",
    "queued": "⏳",
    "done": "✅",
    "stopped": "⏹️",
}

# Discord's error code for "Maximum number of guild roles reached" (250).
_MAX_GUILD_ROLES_CODE = 30005

# The error codes Discord answers a channel creation with that a person can do
# something about: "Missing Permissions" (the bot's role lacks Manage
# Channels), "Missing Access" (the bot can't see where it was asked to create
# the channel), "Unknown Guild" (the bot isn't in the server the connection
# names), and "Maximum number of guild channels reached" (500 per server).
_MISSING_PERMISSIONS_CODE = 50013
_MISSING_ACCESS_CODE = 50001
_UNKNOWN_GUILD_CODE = 10004
_MAX_GUILD_CHANNELS_CODE = 30013

# "Unknown Message". The only 404 that is about the message rather than about
# what was asked to act on it — a webhook route answers 10015 "Unknown Webhook"
# with the same status, and reading that as a card that is gone retires a card
# still on the screen.
_UNKNOWN_MESSAGE_CODE = 10008

# "Unknown Member". The 404 that is about the person asked after, as against
# 10004 "Unknown Guild" and 10003 "Unknown Channel" on the same routes and with
# the same status. Only this one says a reader is not in a conversation; the
# other two say the conversation could not be found, which is the bot's problem
# and not the reader's.
_UNKNOWN_MEMBER_CODE = 10007
# A press Discord no longer holds open: it expired, or was already answered.
_PRESS_GONE_CODES = frozenset({10062, 40060})
_ACK_WINDOW_SECONDS = 3.0
# Discord's code for a file over the server's upload limit.
_FILE_TOO_LARGE_CODE = 40005

# Lining a room up with its channel. A guild bigger than this is never read
# whole: only the people its rooms already have are checked, as without the
# members intent. Reading one is a single Gateway request, but its answer is
# every member, and Discord streams 1000 a second.
_MEMBER_LIST_MAX = 25_000
# How long one read of a guild's members answers for every bridged channel in
# it, so a pass over a guild's rooms reads its members once. Any member or
# permission change in the guild drops it sooner.
_MEMBER_SNAPSHOT_TTL = 120.0
# The longest a guild's member list, or a batch of people asked about, is
# waited for.
_MEMBER_READ_TIMEOUT = 60.0
# People asked about at once by id: Discord's most per request.
_MEMBER_QUERY_BATCH = 100
# Of the people one check could not find in the server, how many are
# confirmed gone one by one. Past that they are left for the next check, so a
# wrong empty answer can never turn into a burst of calls or an emptied room.
_ABSENCE_CHECKS_PER_PASS = 20
# The most people one batch of live member changes puts in rooms, as the
# start-up sync caps its additions: a raid or a big role grant is not
# thousands of new identities at once.
_LIVE_JOINS_MAX = 500

# A user mention, with the `!` older clients write for a nickname, and a role
# mention: what Discord pings from a message's raw content.
_USER_MENTION = re.compile(r"<@!?(\d+)>")
_ROLE_MENTION = re.compile(r"<@&(\d+)>")
# The `<` that opens either one, for breaking a mention already in the text
# `_render_outbound` is given.
_MENTION_OPENING = re.compile(r"<(?=@[!&]?\d+>)")
# Discord takes at most this many ids in each list of `allowed_mentions`.
_ALLOWED_MENTION_IDS_MAX = 100

# A typed in-room command: `!` with a command-shaped word straight after it,
# then whatever arguments follow. "!!" or "! nice" is a message like any other.
_TYPED_COMMAND = re.compile(r"!([A-Za-z][A-Za-z0-9_-]*)(?:\s+(.*))?", re.DOTALL)

# Inserted after the `<` of anything that looks like a Discord entity. Discord
# has no escape for `<`, so the syntax is broken rather than escaped — the same
# technique discord.py uses on `@`.
_ZERO_WIDTH_SPACE = "\u200b"

# How far before a reservation's own timestamp a recovery search starts, and
# how far back it is willing to read. The allowance covers the gap between
# Switch writing the reservation and Discord stamping the message it is looking
# for; the limit stops a busy channel turning one lookup into a history crawl.
_RECOVERY_SKEW = timedelta(seconds=30)

# What a press may cost. Discord allows 100 characters in a component's id
# (`option_press_id` for a card's option) and 80 on its label; the label's
# budget is what is left once the option's number and its separator are in
# front of it.
_MAX_CUSTOM_ID = 100
_MAX_BUTTON_LABEL = 76

# Five buttons to a row and five rows to a message. A card with more options
# than that gets none of them rather than some.
_MAX_BUTTONS = 25

# A select menu holds twenty-five entries of a hundred characters each.
_MAX_MENU_OPTIONS = 25
_MAX_MENU_LABEL = 100
_MENU_PLACEHOLDER = "Pick all that apply"

# The notice a press is owed, collected while the press is being handled.
#
# A refusal is raised deep inside the shared inbound path, which knows the
# person and the reason and nothing about Discord; the only private way to tell
# them is a follow-up on the press itself, addressed by a token that belongs to
# the press rather than to the person. A context variable is what joins the
# two: `tell_actor` leaves the notice here and the press carries it, so nothing
# has to be looked up by actor — two people pressing at once are two tasks with
# a context each, and the same person pressing twice is two presses rather than
# one notice overwriting another.
_PRESS_NOTICE: ContextVar[list[str] | None] = ContextVar(
    "switch_discord_press_notice", default=None
)


# The three buttons that are about a turn rather than about a card, and the one
# thing each of them has to say to be recognised on the way back.
#
# `View activity` sits on the status message and says only what kind of press it
# is: which turn it is about is the message it arrived on, which Discord fills
# in and a client cannot write. `Refresh` sits on a private copy that no journal
# has a row for, so it carries the address of the public message it was opened
# from — a locator, resolved and re-authorised from scratch on every press,
# never taken as evidence of anything.
#
# `Stop current work` is the one that does carry an identifier, because the
# message cannot supply it: a queued turn's status offers to stop the turn in
# front of it rather than itself, and a message nothing has redrawn since names
# the turn its reader can still see rather than whatever is running by the time
# they press.
_ACTIVITY_PREFIX = "swact"
_ACTIVITY_VIEW_ID = f"{_ACTIVITY_PREFIX}:v"
_ACTIVITY_REFRESH_ID = f"{_ACTIVITY_PREFIX}:r"
_INTERRUPT_PREFIX = "swstop"
_ACTIVITY_LABEL = "View activity"
_REFRESH_LABEL = "Refresh"
# Where a turn's log is once its line has gone, said where people first meet
# it: in the agent's greeting, and under the log opened from a running line.
_APPS_MENU_HINT = "right-click your message → Apps → View activity"
_LOG_STAYS_HINT = (
    f"When this turn is done its line goes away; {_APPS_MENU_HINT} to see this again."
)
_GREETING_HINT = f"When I'm done, {_APPS_MENU_HINT} to see what I did."
# What the Apps menu's View activity says on a message that asked no agent
# anything and is no status of ours.
_NO_ACTIVITY_HERE = (
    "There's no agent activity behind this message. Use View activity on the "
    "message you sent an agent."
)

# Discord's small grey "subtext" line, for a status that is a record now.
_SUBTEXT = "-# "
# How long into a turn its clock is written out and redrawn. Discord limits
# edits to messages older than an hour, so past this a running turn's status
# is redrawn only when the turn changes, and shows when it started as a
# timestamp the client counts on by itself.
_WRITTEN_CLOCK_SECONDS = 3600.0


def _turn_clock(elapsed_seconds: float | None, *, ended: bool) -> str | None:
    """How long a turn has run, or ran, for its status line.

    Seconds while it runs, because the line is redrawn often enough for them
    to move. Past the hour a running turn's line is no longer redrawn for the
    clock, so it says when the turn started in a form Discord keeps current:
    "started 2 hours ago". An ended turn's time is fixed, and written out.
    """
    if elapsed_seconds is None:
        return None
    if ended or elapsed_seconds < _WRITTEN_CLOCK_SECONDS:
        return _duration(elapsed_seconds)
    started = int(time.time() - elapsed_seconds)
    return f"started <t:{started}:R>"


def _duration(seconds: float) -> str:
    total = max(int(seconds), 0)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def _quiet(content: RichContent) -> bool:
    """Whether a publication goes out without a push notification.

    A turn's status: it is a line in the channel that only says the agent is
    working, and anyone set to hear every message would otherwise be pinged
    for each one. Still unread, still visible. An attention post and a card
    are the opposite — somebody has to act — and notify as ever.
    """
    return isinstance(content, TurnActivity) and not content.error_summary


# A link prompt's buttons (CHOO-4121). The prompt is a direct message, and a
# press in one carries no server, so each button names the server whose bridge
# sent it as well as the prompt and the position: the shared connection routes
# a press by server, and has nothing else to route this one by.
_PROMPT_PREFIX = "swlnk"


# How long after a channel appears to the bot Switch takes it as added there.
# A channel Switch creates for a room appears to the bot before the room is
# recorded against it; by the time this has passed it is, and the join finds
# the room there rather than making a second one.
SWITCH_ADDED_GRACE_SECONDS = 10.0


def bot_can_post(channel: Any) -> bool:
    """Whether the bot can see and post in this guild text channel, as its
    roles and the channel's overwrites have it."""
    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None)
    if me is None or not isinstance(channel, discord.TextChannel):
        return False
    permissions = channel.permissions_for(me)
    return bool(permissions.view_channel and permissions.send_messages)


def opened_to_bot(
    before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
) -> bool:
    """Whether a change to a channel let the bot into it: a private channel
    someone added Switch to."""
    return not bot_can_post(before) and bot_can_post(after)


def _channel_creation_refused(
    error: discord.HTTPException, channel_name: str
) -> BridgeOperationError:
    """What to raise when Discord refuses to create channel `channel_name`:
    Discord's own error, and what would fix it where a person can.

    A `BridgeOperationError` is what room creation reports back with the
    reason (a 502), so whoever asked for the room, often switch-buddy on a
    person's behalf, can say why it failed. Anything else leaves the request
    as a bare 500 with the reason only in the server log.
    """
    prefix = (
        f"Discord would not create channel #{channel_name} "
        f"({error.status}, code {error.code}: {error.text or 'no message'})"
    )
    if error.code == _MISSING_PERMISSIONS_CODE:
        return BridgeOperationError(
            f"{prefix}. The Switch bot's role on this Discord server is missing "
            "the Manage Channels permission. In Discord, open Server Settings, "
            "then Roles, select the bot's role and turn on Manage Channels, or "
            "re-invite the bot with the permissions in the Connect Discord docs."
        )
    if error.code == _MISSING_ACCESS_CODE:
        return BridgeOperationError(
            f"{prefix}. The Switch bot can't see where the channel would go. "
            "Check that its role has View Channels on this Discord server."
        )
    if error.code == _UNKNOWN_GUILD_CODE:
        return BridgeOperationError(
            f"{prefix}. The Switch bot isn't in the Discord server this "
            "connection names. Invite the bot to that server, or check the "
            "connection's Server ID."
        )
    if error.code == _MAX_GUILD_CHANNELS_CODE:
        return BridgeOperationError(
            f"{prefix}. This Discord server has reached Discord's limit of 500 "
            "channels. Delete some, or bind the room to an existing channel."
        )
    return BridgeOperationError(f"{prefix}.")


def _private_chat_member_refused(
    error: discord.HTTPException, channel_name: str, user_name: str
) -> BridgeOperationError:
    """What to raise when Discord won't say who a private chat's person is on
    the server, before its channel is made. Like `_channel_creation_refused`,
    a `BridgeOperationError` so the chat fails with the reason, not a bare
    500."""
    prefix = (
        f"Discord would not add {user_name} to private channel #{channel_name} "
        f"({error.status}, code {error.code}: {error.text or 'no message'})"
    )
    if error.code == _UNKNOWN_MEMBER_CODE:
        return BridgeOperationError(
            f"{prefix}. {user_name} isn't a member of the Discord server this "
            "connection names. Join that server, then try again."
        )
    return BridgeOperationError(f"{prefix}.")


# A menu's id ends in a word where a button's ends in its position, so neither
# reads as the other.
_PICKS_SUFFIX = "picks"


def _picks_id(token: str) -> str:
    return f"{OPTION_PRESS_PREFIX}:{token}:{_PICKS_SUFFIX}"


def _parse_picks_id(custom_id: str) -> str | None:
    """The card a menu's answer names, or None if it is not one of ours."""
    parts = custom_id.split(":")
    if len(parts) != 3 or parts[0] != OPTION_PRESS_PREFIX:
        return None
    if parts[2] != _PICKS_SUFFIX or not parts[1]:
        return None
    return parts[1]


def _prompt_id(guild_id: int, token: str, position: int) -> str:
    return f"{_PROMPT_PREFIX}:{guild_id}:{token}:{position}"


def _parse_prompt_id(custom_id: str) -> tuple[int, str, int] | None:
    """The server, prompt and button a press on a link prompt names, or None
    if it is not one.

    Read as strictly as `parse_option_press_id`, and trusted no further: the server
    only decides which bridge is asked, and the token is resolved against the
    stored request there, from the account Discord says pressed it.
    """
    parts = custom_id.split(":")
    if len(parts) != 4 or parts[0] != _PROMPT_PREFIX:
        return None
    guild, token, digits = parts[1], parts[2], parts[3]
    if not token or not all(
        part.isascii() and part.isdecimal() for part in (guild, digits)
    ):
        return None
    position = int(digits)
    return (int(guild), token, position) if position > 0 else None


def prompt_guild(custom_id: str) -> int | None:
    """The server whose bridge sent the link prompt a press is on, or None if
    it is not a press on one."""
    prompt = _parse_prompt_id(custom_id)
    return None if prompt is None else prompt[0]


def edit_author_id(payload: discord.RawMessageUpdateEvent) -> int | None:
    """The author id of a raw message update, from its updated message, cached
    message, or raw gateway payload, or None when the update carries none."""
    for candidate in (
        getattr(payload, "message", None),
        getattr(payload, "cached_message", None),
    ):
        author = getattr(candidate, "author", None)
        author_id = getattr(author, "id", None)
        if isinstance(author_id, int):
            return author_id
    data = getattr(payload, "data", None)
    if isinstance(data, Mapping):
        raw_author = data.get("author")
        if isinstance(raw_author, Mapping):
            raw_id = raw_author.get("id")
            if isinstance(raw_id, int):
                return raw_id
            if isinstance(raw_id, str) and raw_id.isdigit():
                return int(raw_id)
    return None


def _interrupt_id(turn_id: str) -> str:
    return f"{_INTERRUPT_PREFIX}:{turn_id}"


def _refresh_id(ref: str) -> str:
    return f"{_ACTIVITY_REFRESH_ID}:{ref}"


def _parse_refresh_id(custom_id: str) -> str | None:
    """The public status message a refresh is about, or None if it is not one.

    Read as strictly as `parse_option_press_id`, and trusted no further: what comes
    back is an address, and every check the first view passed is made again
    against it. A reference to a message showing nothing, or to one this reader
    may not read, answers exactly as it would have on the way in.
    """
    parts = custom_id.split(":", 2)
    if len(parts) != 3:
        return None
    prefix, kind, ref = parts
    if prefix != _ACTIVITY_PREFIX or kind != "r" or not ref:
        return None
    return ref


def _conversation_in(ref: str) -> int | None:
    """The channel or thread half of a `<location>:<message>` address.

    Which conversation a reference names, rather than which message in it: the
    message is the journal's business, and where it is showing is what decides
    whether the reader in front of us is entitled to any of it. Refuses
    anything that is not a pair of Discord ids, because this one is read off a
    press rather than out of our own records.
    """
    location, _, message = ref.partition(":")
    if not location.isdigit() or not message.isdigit():
        return None
    return int(location)


def _parse_interrupt_id(custom_id: str) -> str | None:
    """The turn a stop press names, or None if the press is not one.

    Split once, so a turn id a provider chose to put a colon in comes back
    whole. What comes back is a claim and is treated as one: the session it
    stops is the one behind the message the press arrived on, and this only
    says which of that session's turns the button was drawn against.
    """
    prefix, separator, turn_id = custom_id.partition(":")
    if prefix != _INTERRUPT_PREFIX or not separator or not turn_id:
        return None
    return turn_id


def _render_card(
    spec: UISpec, *, interactive: bool
) -> tuple[list[discord.Embed], discord.ui.View | None]:
    """`ui_spec_to_message`, with a card over Discord's limits refused before
    anything is sent."""
    try:
        return ui_spec_to_message(spec, interactive=interactive)
    except ValueError as error:
        raise CardRejectedError(str(error)) from error


@contextlib.contextmanager
def _card_refusals() -> Iterator[None]:
    """A card Discord answers with a 4xx was not posted: `CardRejectedError`,
    so the text goes instead. A `ValueError` is not converted here: discord.py
    parses the response inside the send, so one may mean the card did post."""
    try:
        yield
    except discord.HTTPException as error:
        if 400 <= error.status < 500 and error.status != 429:
            raise CardRejectedError(str(error)) from error
        raise


# The modal an agent's owner answers its secret request in, its custom id
# naming the request. Discord caps a text input at 4000 characters; a longer
# value is given in Console. Discord forgets a modal nobody submits; this is
# how long discord.py keeps its copy.
SECRET_FORM_PREFIX = "swsecret:"
SECRET_VALUE_MAX = 4000
SECRET_FORM_SECONDS = 15 * 60


def secret_modal(form: SecretForm) -> discord.ui.Modal:
    """`form` as a Discord modal: a paragraph input for the value."""
    modal: discord.ui.Modal = discord.ui.Modal(
        title="Give a secret",
        custom_id=f"{SECRET_FORM_PREFIX}{form.request_id}",
        timeout=SECRET_FORM_SECONDS,
    )
    modal.add_item(
        discord.ui.TextDisplay(
            f"**{discord.utils.escape_markdown(form.agent_name)}** asks for "
            f"`{form.name}`:\n{discord.utils.escape_markdown(form.purpose)}"
        )
    )
    modal.add_item(
        discord.ui.Label(
            text="Value",
            description=(
                f"Up to {SECRET_VALUE_MAX} characters. Give a longer one in "
                "Switch Console."
            ),
            component=discord.ui.TextInput(
                custom_id="value",
                style=discord.TextStyle.paragraph,
                max_length=SECRET_VALUE_MAX,
            ),
        )
    )
    return modal


def submitted_fields(components: list[Any]) -> dict[str, str]:
    """Each input's custom id and what was submitted in it, from a modal
    submission's components, labels and rows unwrapped."""
    fields: dict[str, str] = {}
    for component in components:
        if not isinstance(component, dict):
            continue
        if "component" in component:
            fields |= submitted_fields([component["component"]])
        elif "components" in component:
            fields |= submitted_fields(list(component["components"]))
        elif "custom_id" in component:
            values = component.get("values") or [component.get("value") or ""]
            fields[str(component["custom_id"])] = str(values[0])
    return fields


def _press_age(interaction: discord.Interaction) -> float:
    """Seconds since Discord created the interaction, by this process's clock."""
    created = discord.utils.snowflake_time(int(interaction.id))
    return (discord.utils.utcnow() - created).total_seconds()


def _press_action(custom_id: str) -> tuple[str, str] | None:
    """The Switch action a press carries and what it names, or None if not ours.

    Four buttons arrive here and they name different things — a request
    card's option names the card, a link prompt's names the prompt, a stop
    names the turn, an agent card's button names itself — but they leave by
    the same door, because what happens next is the same for all:
    acknowledge inside Discord's three seconds, then hand the press to the
    shared inbound path and tell the presser alone whatever comes back. A
    prompt's button reads back as a request card option's does, its position
    and its token, so the shared path tells the two apart by the token alone.
    """
    card_button = parse_button_press_id(custom_id)
    if card_button is not None:
        return card_button
    turn_id = _parse_interrupt_id(custom_id)
    if turn_id is not None:
        return INTERRUPT_ACTION, turn_id
    prompt = _parse_prompt_id(custom_id)
    if prompt is not None:
        _guild, token, position = prompt
        return position_action(position), token
    menu = _parse_picks_id(custom_id)
    if menu is not None:
        return PICKS_ACTION, menu
    press = parse_option_press_id(custom_id)
    if press is None:
        return None
    token, position = press
    return position_action(position), token


def _menu_label(control: Control) -> str:
    """What a menu entry says: the option's number, as the body numbers it."""
    label = control.label.strip() or f"Option {control.position}"
    text = f"{control.position}. {label}"
    if len(text) > _MAX_MENU_LABEL:
        text = text[: _MAX_MENU_LABEL - 1].rstrip() + "…"
    return text


_RECOVERY_LIMIT = 100


def _said_after(last_message_id: int | None, since: datetime) -> bool:
    """Whether a place whose newest message is `last_message_id` may hold one
    newer than `since`. A place whose newest message is not known is read."""
    return (
        last_message_id is None or discord.utils.snowflake_time(last_message_id) > since
    )


# Waited when Discord says it is rate limiting but does not say for how long.
# Its buckets are short, so this is a floor that keeps the caller's backoff in
# the right order of magnitude rather than a figure Discord commits to.
_THROTTLE_FALLBACK = 5.0


def _throttle_delay(error: discord.HTTPException) -> float:
    """How long a 429 asks us to wait, from wherever Discord put the number.

    `RateLimited` carries it as a float. An `HTTPException` does not: the
    library parses the 429 body down to its `message` and drops the rest, so
    the header is what is left. Falls back to a constant rather than to zero —
    retrying a throttle immediately is how a throttle becomes a ban.
    """
    response = getattr(error, "response", None)
    raw = getattr(response, "headers", {}).get("Retry-After") if response else None
    try:
        return float(raw) if raw is not None else _THROTTLE_FALLBACK
    except (TypeError, ValueError):
        return _THROTTLE_FALLBACK


def _as_rich_failure(
    error: Exception, *, description: str, text: str
) -> RichContentFailed | None:
    """Discord's answer, or no answer at all.

    `None` means the send may or may not have happened, and the caller must
    keep its reservation: `RichContentFailed` is a licence to discard one and
    try again, which on a request card is a licence to ask the same question
    twice.

    A 4xx is Discord refusing, and Discord refusing is an answer. A 5xx is not:
    discord.py has already retried it several times by then, and each of those
    attempts may have been the one that landed before the response was lost.
    Neither is a timeout or a dropped connection, which arrive as
    `aiohttp` and `asyncio` errors rather than as anything Discord said.

    A 429 is an answer, but not that one. It arrives two ways — as
    `RateLimited` when the library declines to sleep through it, and as a plain
    `HTTPException` when the webhook transport has exhausted its own retries or
    when the response is missing the header the library needs to classify it —
    and both mean wait, not stop. Reading only the first shape turned a
    throttle into a refusal and threw away the delay Discord had just supplied.
    """
    if isinstance(error, discord.RateLimited):
        return RichContentThrottled(retry_after=error.retry_after, text=text)
    if isinstance(error, discord.HTTPException) and error.status == 429:
        return RichContentThrottled(retry_after=_throttle_delay(error), text=text)
    if isinstance(error, discord.DiscordServerError):
        return None
    if isinstance(error, discord.HTTPException | ValueError):
        return RichContentFailed(f"{description}: {error}", text=text)
    return None


#: Words Discord refuses anywhere in a webhook's name, in any case.
_FORBIDDEN_NAME_WORDS = re.compile(r"discord|clyde", re.IGNORECASE)
#: What is left between two words once a forbidden one is taken out.
_NAME_GAP = re.compile(r"[\s_.-]{2,}")
#: The longest name Discord takes for a webhook.
_NAME_LIMIT = 80


class _WebhookIdentity:
    """Keep one accepted identity across chunks and attachment retries."""

    def __init__(self, label: str, identifier: str) -> None:
        self._label = label
        self._identifier = identifier
        self._fallback = self._fallback_name(label, identifier)
        self._refused = not self._valid_name(label)
        if self._refused:
            logger.warning(
                "Discord cannot use display name %r for agent %r; posting as %r instead",
                label[:160],
                identifier[:160],
                self._fallback,
            )

    @staticmethod
    def _valid_name(name: str) -> bool:
        return (
            1 <= len(name) <= _NAME_LIMIT
            and bool(name.strip())
            and not _FORBIDDEN_NAME_WORDS.search(name)
        )

    @staticmethod
    def _readable(name: str) -> str:
        """`name` with what Discord refuses in it taken out, and cut to length."""
        cleaned = _NAME_GAP.sub(" ", _FORBIDDEN_NAME_WORDS.sub(" ", name))
        cleaned = cleaned.strip(" _.-")
        if len(cleaned) > _NAME_LIMIT:
            cleaned = cleaned[: _NAME_LIMIT - 1].rstrip() + "…"
        return cleaned

    @classmethod
    def _fallback_name(cls, label: str, identifier: str) -> str:
        """What to post as when Discord will not take `label`.

        The identifier when Discord takes it. Otherwise the label, or failing
        that the identifier, with the words Discord refuses taken out and cut
        to Discord's length, so a reader still recognises the agent; and as a
        last resort `Switch agent`. A name differing from the label only in
        case is passed over: Discord refusing the label for a reason of its own
        would refuse that too.
        """
        if identifier.strip() and cls._valid_name(identifier):
            return identifier
        for name in (cls._readable(label), cls._readable(identifier)):
            if name and cls._valid_name(name) and name.casefold() != label.casefold():
                return name
        return "Switch agent"

    def _fallback_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._fallback == self._identifier:
            return payload
        if "embed" in payload or "embeds" in payload:
            raise CardRejectedError(
                "Webhook identity disclosure requires a payload without embeds"
            )
        named = self._label if self._label.strip() else self._identifier
        disclosure = discord.Embed()
        disclosure.set_footer(
            text=(
                f"From the agent {named[:512]}. Discord doesn't allow that name "
                f"here, so it's shown as {self._fallback}."
            )
        )
        return {
            **payload,
            "embeds": [disclosure],
            "suppress_embeds": False,
        }

    async def send(self, webhook: discord.Webhook, payload: dict[str, Any]) -> Any:
        """Post `payload`, which must survive being sent twice."""
        return await self.send_rebuilding(webhook, lambda: payload)

    async def send_rebuilding(
        self, webhook: discord.Webhook, build_payload: Callable[[], dict[str, Any]]
    ) -> Any:
        """Post a payload rebuilt for each attempt.

        For the attachment path alone: an attempt reads the `discord.File` it
        was handed, so a retry that reused it would upload nothing."""
        if self._refused:
            return await webhook.send(
                username=self._fallback, **self._fallback_payload(build_payload())
            )
        try:
            return await webhook.send(username=self._label, **build_payload())
        except discord.HTTPException as e:
            if e.status != 400 or self._label == self._fallback:
                raise
            self._refused = True
            logger.warning(
                "Discord refused the display name %r as a webhook username (%s); "
                "posting as %r instead",
                self._label[:160],
                e,
                self._fallback,
            )
            return await webhook.send(
                username=self._fallback, **self._fallback_payload(build_payload())
            )


class DiscordConnectionConfig(BridgeConnectionConfig):
    # The token is required on the registration form, which only ever creates
    # a self-registered bridge. The model allows it absent because the install
    # flow writes shared bridges without one; the validator below decides.
    model_config = ConfigDict(json_schema_extra={"required": ["bot_token", "guild_id"]})

    #: Optional because it depends on `event_delivery`, which the validator
    #: below enforces: the self-registered bridge opens its own connection and
    #: needs a token; the distributed bridge routes through the one shared
    #: connection and carries none — its token is deployment config.
    bot_token: str | None = None
    #: Discord's API calls a server a guild; its own app calls the id a Server ID.
    guild_id: str = Field(title="Server ID")
    #: How this bridge's events reach it, and which is decided by which Discord
    #: app the install came from rather than by an operator's preference.
    #:
    #: `own_connection` is the self-registered app: Switch opens a Gateway
    #: connection scoped to this guild with the token above. `shared` is the
    #: distributed app: the bridge opens nothing and registers its guild with
    #: the one deployment-level connection instead, so it holds no token.
    #:
    #: Hidden from the registration form because it is not a question the
    #: operator filling that form can be asked: reaching the form means the
    #: self-registered app, and the shared value is written by the install flow.
    event_delivery: SkipJsonSchema[Literal["own_connection", "shared"]] = (
        "own_connection"
    )
    # Both registration forms build themselves from this schema, so what is
    # written here is the only explanation an operator gets next to the
    # checkbox.
    agent_roles: bool = Field(
        default=True,
        title="Agent name autocomplete",
        description=(
            "Give each agent a mentionable Discord role so its name completes "
            "when you type @. Needs Manage Roles."
        ),
    )

    @model_validator(mode="after")
    def _token_matches_delivery(self) -> DiscordConnectionConfig:
        """Refuse the two half-states that look configured and cannot work.

        An own-connection bridge with no bot token opens no Gateway connection,
        so it would receive nothing — the silent failure the token is there to
        prevent. A shared bridge carrying a token is the opposite mistake: a
        credential for a connection this bridge does not own, read as evidence
        that it does.
        """
        if self.event_delivery == "own_connection" and not self.bot_token:
            raise ValueError(
                "bot_token is required: without it Switch opens no Gateway "
                "connection and this bridge would receive no Discord events."
            )
        if self.event_delivery == "shared" and self.bot_token:
            raise ValueError(
                "bot_token must be empty for a shared-connection bridge; the "
                "distributed Discord app's token is deployment config, not "
                "this install's."
            )
        return self


class DiscordAdapter(PlatformAdapter):
    """Discord collaboration bridge adapter.

    Single-bot identity model like Slack: all agents post through one bot
    application, differentiated per message via channel webhooks (Discord
    webhooks accept a per-message username and avatar_url). Inbound events
    arrive over a Gateway WebSocket session scoped to the configured guild
    (an outbound connection — no public ingress needed); outbound goes
    through the REST API.

    Rooms are provisioned lazily: Discord has no "app invited to channel"
    signal (the bot sees every channel its permissions allow), so a channel's
    Switch room is created by the bridge core on the first bridged message
    rather than eagerly for the whole guild.
    """

    display_name: ClassVar[str] = "Discord"
    channel_on_delete = "deleted"
    docs_slug: ClassVar[str | None] = "discord"
    # Quiet, a bridge with its own token logs in for the API alone and opens
    # no Gateway socket. A shared-delivery bridge opens none either way: it
    # listens where the shared connection runs (`held_with`).
    keeps_quiet_unless_listening: ClassVar[bool] = True
    direct_chats_are_buddy_chats: ClassVar[bool] = True

    @classmethod
    def held_with(cls, connection_config: dict[str, object]) -> tuple[str, str] | None:
        if connection_config.get("event_delivery") == "shared":
            return (DISCORD_GATEWAY, DISCORD_GATEWAY_KEY)
        return None

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        """Log in with the bot token, which fetches the bot's own user.

        A bridge on the distributed app holds no token of its own; the
        deployment's is checked when its shared connection opens.
        """
        config = DiscordConnectionConfig.model_validate(connection_config)
        if config.event_delivery == "shared":
            return
        assert config.bot_token is not None  # guaranteed by the validator
        client = discord.Client(intents=discord.Intents.none())
        try:
            await client.login(config.bot_token)
        except discord.LoginFailure as exc:
            raise BridgeCredentialError(
                "Discord rejected the bot token. Copy it again from the "
                "Developer Portal (your application -> Bot -> Reset Token)."
            ) from exc
        except discord.HTTPException as exc:
            raise BridgeCredentialError(
                f"Discord did not accept the bot token: {exc}"
            ) from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise BridgeCredentialError(
                f"Could not reach Discord to check the bot token: "
                f"{exc or type(exc).__name__}. Try again."
            ) from exc
        finally:
            await client.close()

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        if isinstance(exc, discord.LoginFailure):
            return "auth_failed"
        if isinstance(exc, discord.DiscordException):
            return "platform_error"
        return None

    @classmethod
    def classify_error(cls, exc: BaseException) -> BridgeErrorKind | None:
        """`Forbidden`, `NotFound` and `DiscordServerError` are all
        `HTTPException`s carrying their status, so the status decides: a 403
        (the bot lacks a permission in that channel) is `forbidden`, a 401 a
        token Discord no longer accepts. A 429 the library declined to sleep
        through is `RateLimited`, which is not one."""
        if isinstance(exc, discord.LoginFailure):
            return "auth"
        if isinstance(exc, discord.RateLimited):
            return "rate_limited"
        if isinstance(exc, discord.HTTPException):
            return error_kind_for_status(exc.status)
        if isinstance(exc, discord.GatewayNotFound | discord.ConnectionClosed):
            return "network"
        return None

    # Discord linkifies only http(s), so the `switchdash://` deeplink needs the
    # https redirect (`GATEWAY_PUBLIC_URL`) to be clickable here.
    renders_custom_url_schemes: ClassVar[bool] = False

    draws_session_activity: ClassVar[bool] = True

    # A problem somebody has to act on gets its own reply, because the status
    # it would otherwise be an edit to is a message they have already read.
    separate_attention_slot: ClassVar[bool] = True

    # Discord subscribes you to a thread you started, were mentioned in, or
    # have spoken in — and to nothing else. The person who asked from the
    # channel root is in none of those, so a reply that names nobody reaches
    # nobody.
    notifies_only_by_mention: ClassVar[bool] = True

    # A thread on Discord is a sidebar entry and a subscription for everyone
    # in it, so one per message asked at the channel root fills the sidebar.
    # What answers such a message stays in the channel beside it.
    threads_answers_to_root_messages: ClassVar[bool] = False
    channel_mention: ClassVar[str | None] = "@everyone"
    #: Discord shows a bot's message to one member of a channel only in answer
    #: to an interaction, and a posted message is not one, so a notice about
    #: it goes to them as a direct message from the bot.
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "direct_message"

    # The status is one short line in the channel, watched for its clock, so
    # the seconds moving is the line doing its job: still for longer than a
    # few seconds, it reads as stuck. Every three seconds for the first hour,
    # one edit a turn well inside Discord's five per five seconds in a
    # channel; Discord limits edits to messages older than that, so past it
    # the line shows a timestamp the client keeps current instead.
    redraws_for_elapsed_time: ClassVar[bool] = True
    clock_redraw_seconds: ClassVar[float] = 3.0
    clock_redraws_for_seconds: ClassVar[float | None] = _WRITTEN_CLOCK_SECONDS

    # A cleared attention post would otherwise stay as a second status line.
    removes_cleared_attention: ClassVar[bool] = True

    # A finished turn's line is only in the way between a question and its
    # answer: it comes down, ✅ (or ⏹️) takes the place of 👀 on the question,
    # and the activity is a right-click away (Apps → View activity).
    removes_finished_status: ClassVar[bool] = True

    supports_activity_reactions: ClassVar[bool] = True
    supports_queue_reaction: ClassVar[bool] = True

    # Every agent posts through one bot application, so there is one 👀 between
    # them: the first turn to want it adds it and the last to finish removes it.
    activity_reactions_per_agent: ClassVar[bool] = False

    # `find_request_card` reads a channel's history back and matches a card by
    # the handle printed on it, so an unacknowledged send can still be bound to
    # the message it produced.
    recovers_uncertain_posts: ClassVar[bool] = True

    # Left False: a webhook message carries no metadata this bridge can set,
    # so the handle a card prints is the only thing a search has to match on.
    # A card is therefore recoverable and a turn's activity, which prints no
    # handle, is not — see `find_request_card`. Not a property of Discord: a
    # marker carried some other way would make this True.
    carries_publication_marker: ClassVar[bool] = False

    #: An answered, cancelled or expired card is edited down to one line saying
    #: what became of it and who decided (`request_record`), with its buttons
    #: taken off, rather than deleted. A deleted card left the channel with no
    #: sign that a question had been asked and answered, and a person whose
    #: press settled it was told nothing at all. `remove_publication` is kept
    #: and kept honest because the flag is the whole of the decision and the
    #: deletion is what a reversal would need.
    removes_answered_cards: ClassVar[bool] = False

    @classmethod
    def claimed_workspace(cls, connection_config: dict[str, object]) -> str | None:
        return f"Discord server {connection_config['guild_id']}"

    def __init__(self, *, config: DiscordConnectionConfig) -> None:
        super().__init__()
        self._config = config
        self._guild_id = int(config.guild_id)
        # Channels whose name this bridge has reported since it started.
        self._channel_names_seen: set[int] = set()
        # Channels that appeared to the bot, waiting out
        # `SWITCH_ADDED_GRACE_SECONDS` before Switch takes itself as added.
        self._switch_added_waits: dict[int, asyncio.Task[None]] = {}
        # The Gateway socket lives on the connection, not the adapter: the
        # socket is per bot token and the adapter is per guild. Intents are
        # built here and handed over, so the socket owner does not decide them.
        #
        # A self-registered bridge owns its connection, built now from its
        # token. A distributed (shared-delivery) bridge owns none: it is inert
        # until it is attached to the one deployment-level connection, which is
        # not built yet — so `_connection` stays None and every outbound path
        # fails loud through `_require_connection` rather than pretending.
        #
        # Ownership is recorded here, not inferred from `_connection` later: once
        # a shared bridge is attached, `_connection` points at the deployment's
        # one shared socket, and `stop()` must detach from it rather than close
        # it — closing it would drop every other tenant's Discord traffic too.
        self._owns_connection = config.event_delivery == "own_connection"
        self._connection: DiscordConnection | None = None
        self._attached_generation: int | None = None
        if self._owns_connection:
            assert config.bot_token is not None  # guaranteed by the validator
            self._connection = DiscordConnection(
                bot_token=config.bot_token,
                intents=self._build_intents(),
                command_guild_id=self._guild_id,
            )
        # Fired the moment a shared connection is attached, so the start-time
        # work that needed it (identities, notices, member sync) can run. Set by
        # CollaborationCore; None on an own-connection bridge, which is never attached.
        self._on_attached: Callable[[], None] | None = None
        # (channel id, webhook name) -> webhook the bridge posts through there.
        self._webhooks: dict[tuple[int, str], discord.Webhook] = {}
        # Ids of webhooks the bridge has minted/adopted, for echo dropping.
        self._webhook_ids: set[int] = set()
        # Of those, the ones this application created — the only ones Discord
        # will let carry buttons. See `_application_owns`.
        self._owned_webhooks: set[int] = set()
        # The press on an agent card's button, by message ref, held while the
        # press is handled so `settle_card_press` can redraw that message.
        self._pressed_cards: dict[str, discord.Interaction] = {}
        self._seen_ids: OrderedDict[int, None] = OrderedDict()
        self._seen_ids_max = 1000
        # Discord user id ↔ username caches, for mention translation both ways.
        self._user_names: dict[int, str] = {}
        self._username_to_id: dict[str, int] = {}
        # Message refs currently carrying an activity reaction. One bot serves
        # every agent here, so a mark belongs to the application rather than to
        # whichever agent asked for it.
        self._marked: set[tuple[str, ActivityMark]] = set()
        # Set once Discord has told us it will not host agent roles, so the
        # bridge stops asking and says so only once.
        self._agent_roles_off_reason: str | None = None
        # Folded agent name -> the guild role that agent is mentioned by, for
        # the roles this bridge has minted or adopted. Only these are rendered
        # as role pills on the way out: a role carries no metadata on Discord,
        # so anything wider would risk turning a passing "@moderators" into a
        # real ping of somebody's real role.
        self._agent_role_ids: dict[str, int] = {}
        # Every agent of the workspace, by name, with the name people see for
        # it: what an argument naming an agent suggests (`suggest_agents`).
        # Kept from the identity calls, which name every agent at start and
        # each one as it changes.
        self._agent_labels: dict[str, str] = {}
        # Account commands run as slash commands, acknowledged privately and
        # waiting on their answer (`answer_command`), by interaction id.
        self._held_commands: dict[str, discord.Interaction] = {}
        # A guild-wide read of who can see each bridged channel, with when it
        # was read: channel id -> {person id: name}. See `_channel_viewers`.
        self._member_snapshot: tuple[float, dict[str, dict[str, str]]] | None = None
        self._member_snapshot_lock = asyncio.Lock()
        # People asked about by id while checking rooms without the members
        # intent: id -> (when, their Member, or None if not in the server).
        self._member_lookups: dict[str, tuple[float, Any]] = {}
        # An own-connection bridge gathers its guild's member and permission
        # changes itself; a shared one is handed them by the shared client,
        # which gathers them for every guild.
        self._member_changes = GuildChangeBatcher(self._flush_member_changes)
        self._permission_changes = PermissionChangeBatcher(
            self._flush_permission_changes
        )

    # ── Lifecycle ────────────────────────────────────────────────────────────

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
        # Single-bot identity model: agents share the one Discord bot via
        # per-message webhook username/avatar override, so there is no
        # per-agent join to detect. Channel joins have no Discord signal
        # either (visibility is permission-based), so rooms are created
        # lazily on first message and the join callbacks stay unused.
        self._on_agent_joined = on_agent_joined
        self._on_user_joined = on_user_joined
        self._on_app_joined = on_app_joined

        if self._config.event_delivery == "shared":
            # Inert: a shared-delivery bridge opens no connection of its own and
            # is not yet attached to the shared one. It exists as a bridge — its
            # rooms, the operator's list, moderation — but neither sends nor
            # receives until the shared Gateway connection is built and hands it
            # its guild. The callbacks are kept for that moment.
            logger.info(
                "Discord bridge for guild %s registered inert (shared delivery); "
                "awaiting the shared Gateway connection",
                self._config.guild_id,
            )
            return

        conn = self._require_connection()
        if not self._listening:
            # Another process holds the bridge and listens for it. This copy
            # serves the requests that reach it, over the API alone.
            await conn.login()
            logger.info(
                "Discord adapter logged in as %s (guild %s), quiet: another "
                "process listens",
                conn.client.user,
                self._config.guild_id,
            )
            return

        # One guild, one handler; the DM handler is the same adapter so direct
        # messages still reach it. The connection routes each message by guild
        # id, which for a single-guild bridge is exactly the old filter.
        conn.register_message_handler(self._guild_id, self._handle_message)
        conn.set_dm_handler(self._handle_message)
        conn.set_interaction_handler(self._make_on_interaction())
        conn.set_channel_update_handler(self.dispatch_channel_update)
        conn.set_channel_create_handler(self.dispatch_channel_create)
        conn.set_member_change_handler(self._member_changes.add)
        conn.set_permission_change_handler(self._permission_changes.add)
        conn.set_takeback_handlers(
            on_message_delete=self.dispatch_message_delete,
            on_bulk_message_delete=self.dispatch_bulk_message_delete,
            on_message_edit=self.dispatch_message_edit,
            on_channel_delete=self.dispatch_channel_delete,
            on_thread_delete=self.dispatch_thread_delete,
        )
        conn.set_reaction_handler(self._on_own_connection_reaction)
        await conn.connect(
            commands=[
                *build_app_commands(
                    self._handle_slash_command, self.suggest_agents, self.feature_flags
                ),
                *build_message_commands(self.view_activity_of),
            ],
        )
        logger.info(
            "Discord adapter connected as %s (guild %s)",
            conn.client.user,
            self._config.guild_id,
        )

    @staticmethod
    def _build_intents() -> discord.Intents:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.dm_messages = True
        intents.guild_reactions = True
        intents.dm_reactions = True
        intents.message_content = True
        intents.members = True
        return intents

    def _make_on_interaction(
        self,
    ) -> Callable[[discord.Interaction], Coroutine[Any, Any, None]]:
        async def on_interaction(interaction: discord.Interaction) -> None:
            try:
                await self._handle_interaction(interaction)
            except Exception:
                logger.exception("Failed to handle a press on a Discord card")

        return on_interaction

    async def stop(self) -> None:
        # Only an own-connection bridge closes the socket, because only it owns
        # one. A shared-delivery bridge detaches from the shared socket instead:
        # closing it here would take down every other tenant's Discord traffic,
        # and dropping the reference lets a restarted bridge re-attach to the
        # live connection on its next event rather than hold a stale one.
        if self._owns_connection:
            if self._connection is not None:
                await self._connection.close()
        else:
            self._connection = None
            self._attached_generation = None
        self._webhooks.clear()
        self._owned_webhooks.clear()
        self._member_changes.close()
        self._permission_changes.close()
        self._forget_members()
        for wait in self._switch_added_waits.values():
            wait.cancel()
        self._switch_added_waits.clear()
        logger.info("Discord adapter stopped")

    def set_on_attached(self, callback: Callable[[], None]) -> None:
        self._on_attached = callback

    def awaiting_shared_connection(self) -> bool:
        return not self._owns_connection and self._connection is None

    def attach_shared_connection(self, connection: DiscordConnection) -> None:
        """Attach the shared Gateway connection to an inert shared bridge.

        A shared-delivery bridge is built inert (no connection of its own); the
        deployment-level Gateway client injects its connection here so the
        adapter's inbound handling and its outbound posting both run against it.
        A bridge started while the connection is up is attached as it starts,
        before anything in it runs; the rest are attached when the connection
        first comes up, and an event reaching a bridge attaches it too, as a
        backstop. An attach after start fires `_on_attached`, which re-runs the
        start-time work that needed the connection (agent identities,
        connection notices, member sync).
        Idempotent per connection generation: an own-connection bridge already
        has one and is left alone, and repeated calls for the same generation
        are no-ops. A new generation (after a shared-connection reconnect or
        hand-over) re-fires `_on_attached` so start-time work interrupted by
        the close runs again.
        """
        if self._owns_connection:
            return
        generation = getattr(connection, "generation", 0)
        if self._connection is connection and self._attached_generation == generation:
            return
        if self._connection is not None and self._connection is not connection:
            return
        self._connection = connection
        self._attached_generation = generation
        if self._on_attached is not None:
            self._on_attached()

    async def dispatch_inbound(self, message: discord.Message) -> None:
        """Handle one inbound Gateway message the shared client routed here.

        The shared connection resolves a guild to this bridge and calls this;
        the self-registered connection calls the same handler directly. Kept a
        thin public entry so the shared client does not reach into the adapter.
        """
        await self._handle_message(message)

    async def dispatch_slash(
        self,
        interaction: discord.Interaction,
        command: InRoomCommand,
        values: dict[str, Any],
    ) -> None:
        """Handle one slash invocation the shared client routed here by guild.

        The self-registered connection reaches the same handler through the
        command tree it owns; the shared connection registers commands globally
        and routes each invocation to the bridge its guild resolves to.
        """
        await self._handle_slash_command(interaction, command, values)

    async def dispatch_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        """A channel in this bridge's guild changed: tell the bridge what it is
        called now, so the room linked to it follows a rename, including one
        made before the bridge followed renames."""
        if after.guild.id != self._guild_id:
            return
        if opened_to_bot(before, after):
            self._switch_added_soon(after.id)
        # Only a rename, or the first word of a channel since this process
        # started, is worth the bridge's lookup; Discord sends an update for
        # every permission or topic change too.
        if before.name == after.name and after.id in self._channel_names_seen:
            return
        self._channel_names_seen.add(after.id)
        if self._on_channel_named is not None:
            await self._on_channel_named(str(after.id), before.name, after.name)

    # ── Taken back on Discord ────────────────────────────────────────────────
    #
    # Reported in the forms `_handle_message` gave the post: the channel is a
    # thread's parent, since a thread is a Switch thread in its parent's room,
    # and the ref is `<channel or thread id>:<message id>`. Posts the bridge
    # made, and ones it never relayed, are the bridge core's to ignore.

    def _not_this_guild(self, guild_id: int | None) -> bool:
        """An event from another guild the bot token is in. A guild-less one is
        a direct message, which only a bridge with its own connection is
        handed."""
        return guild_id is not None and guild_id != self._guild_id

    async def _room_channel_id(self, channel_id: int) -> str:
        """The channel a post in `channel_id` came in under: the parent of a
        thread, the channel itself otherwise."""
        channel = await self._get_channel(channel_id)
        parent_id = getattr(channel, "parent_id", None)
        return str(parent_id if parent_id is not None else channel.id)

    async def dispatch_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        if self._not_this_guild(payload.guild_id):
            return
        await self.report_message_deleted(
            await self._room_channel_id(payload.channel_id),
            f"{payload.channel_id}:{payload.message_id}",
        )

    async def _on_own_connection_reaction(
        self, payload: discord.RawReactionActionEvent, added: bool
    ) -> None:
        await self.dispatch_reaction(payload, added=added)

    async def dispatch_reaction(
        self, payload: discord.RawReactionActionEvent, *, added: bool
    ) -> None:
        """A reaction added to a message or taken off it. Discord names a
        standard emoji by its character and gives a server's own emoji an id,
        which is how a custom one is told apart. The bot's own are left out."""
        if self._not_this_guild(payload.guild_id):
            return
        if payload.user_id == self._require_connection().bot_user_id:
            return
        emoji = payload.emoji
        await self.report_reaction(
            await self._room_channel_id(payload.channel_id),
            f"{payload.channel_id}:{payload.message_id}",
            sender_id=str(payload.user_id),
            reaction=str(emoji.name or ""),
            custom=emoji.id is not None,
            added=added,
        )

    async def dispatch_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        """A moderator's purge: each message is reported on its own, and one
        that fails is logged and does not stop the rest."""
        if self._not_this_guild(payload.guild_id):
            return
        channel_id = await self._room_channel_id(payload.channel_id)
        for message_id in sorted(payload.message_ids):
            message_ref = f"{payload.channel_id}:{message_id}"
            try:
                await self.report_message_deleted(channel_id, message_ref)
            except Exception:
                logger.exception(
                    "Failed to follow the bulk deletion of Discord message %s",
                    message_ref,
                )

    async def dispatch_message_edit(
        self, payload: discord.RawMessageUpdateEvent
    ) -> None:
        """Reported only when the words changed. Discord sends an update for a
        link preview or embed arriving too, with no edit time on a message
        never edited, and the same words where discord.py held the old copy.

        Empty words are not reported: without the message content intent
        Discord withholds a message's words unless it mentions the bot, so an
        edit that drops the mention would read as the author erasing them."""
        if self._not_this_guild(payload.guild_id):
            return
        if edit_author_id(payload) == self._require_connection().bot_user_id:
            return
        message = getattr(payload, "message", None)
        cached = getattr(payload, "cached_message", None)
        data = getattr(payload, "data", None)
        raw_data = data if isinstance(data, Mapping) else {}
        webhook_id = getattr(message, "webhook_id", None) or getattr(
            cached, "webhook_id", None
        )
        if webhook_id is None:
            raw_webhook = raw_data.get("webhook_id")
            if isinstance(raw_webhook, int):
                webhook_id = raw_webhook
            elif isinstance(raw_webhook, str) and raw_webhook.isdigit():
                webhook_id = int(raw_webhook)
        if webhook_id and webhook_id in self._webhook_ids:
            return
        edited_at = getattr(message, "edited_at", None) or raw_data.get(
            "edited_timestamp"
        )
        if edited_at is None:
            return
        content = str(
            getattr(message, "content", None) or raw_data.get("content") or ""
        )
        if not content:
            return
        if cached is not None and getattr(cached, "content", None) == content:
            return
        await self.report_message_edited(
            await self._room_channel_id(payload.channel_id),
            f"{payload.channel_id}:{payload.message_id}",
            content,
        )

    async def dispatch_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        """A channel created in this bridge's guild that the bot can post in.

        Discord has no "add the app to a channel": the bot is in every channel
        its roles and the channel's overwrites let it see. So a channel it can
        post in from the moment it exists, and a private channel opened up to
        it later (`dispatch_channel_update`), is Switch added there, as adding
        the app is on other platforms: the channel gets its room and the
        welcome. Discord does not say who did it."""
        if self._not_this_guild(channel.guild.id) or not bot_can_post(channel):
            return
        self._switch_added_soon(channel.id)

    def _switch_added_soon(self, channel_id: int) -> None:
        """Take Switch as added to `channel_id` once
        `SWITCH_ADDED_GRACE_SECONDS` have passed, if the bot can still post
        there. One wait per channel: a channel that appears and is opened up
        within the wait is one join."""
        if channel_id in self._switch_added_waits or self._on_app_joined is None:
            return
        wait = asyncio.create_task(self._switch_added_after_grace(channel_id))
        self._switch_added_waits[channel_id] = wait
        wait.add_done_callback(
            lambda _done: self._switch_added_waits.pop(channel_id, None)
        )

    async def _switch_added_after_grace(self, channel_id: int) -> None:
        await asyncio.sleep(SWITCH_ADDED_GRACE_SECONDS)
        try:
            channel = await self._get_channel(channel_id)
        except (discord.HTTPException, RuntimeError) as error:
            logger.warning(
                "Not taking Switch as added to Discord channel %s: it can no "
                "longer be read (%s)",
                channel_id,
                error,
            )
            return
        if not bot_can_post(channel) or self._on_app_joined is None:
            return
        logger.info("Switch was added to Discord channel %s", channel_id)
        try:
            await self._on_app_joined(
                InboundAppJoin(
                    channel_id=str(channel_id),
                    channel_type=self._channel_type_of(channel),
                    channel_name=channel.name,
                )
            )
        except Exception:
            logger.exception(
                "Could not connect Discord channel %s that Switch was added to",
                channel_id,
            )

    async def dispatch_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if self._not_this_guild(channel.guild.id):
            return
        await self.report_channel_removed(str(channel.id), deleted=True)

    async def dispatch_thread_delete(
        self, payload: discord.RawThreadDeleteEvent
    ) -> None:
        """A deleted thread is reported as a deleted channel, for a room bound
        to the thread itself. Its posts relayed into the parent channel's room
        stay there: Discord sends no deletion for each, and the bridge core has
        no way yet to delete a thread of a room."""
        if self._not_this_guild(payload.guild_id):
            return
        await self.report_channel_removed(str(payload.thread_id), deleted=True)

    async def dispatch_interaction(self, interaction: discord.Interaction) -> None:
        """Handle one press on a card's button the shared client routed here.

        The self-registered connection calls the same handler directly; the
        shared connection receives every guild's presses and routes each by
        guild, as it does slash invocations.
        """
        await self._handle_interaction(interaction)

    # ── Channel membership ───────────────────────────────────────────────────
    #
    # Discord has no channel membership: someone is in a channel when they are
    # in the server and allowed to see it. See `members.py` for how the
    # changes arrive and are kept within Discord's limits.

    async def _flush_member_changes(
        self, guild_id: int, changes: list[GuildMemberChange]
    ) -> None:
        await self.dispatch_member_changes(changes)

    async def _flush_permission_changes(
        self, guild_id: int, channel_ids: set[int] | None
    ) -> None:
        if guild_id == self._guild_id:
            self.dispatch_permission_change(channel_ids)

    def _forget_members(self) -> None:
        """Drop what was read about the guild's members: it may be stale."""
        self._member_snapshot = None
        self._member_lookups.clear()

    def _cached_guild(self) -> Any:
        """This bridge's guild as the Gateway described it, with its roles
        and channels, or None where this process has no socket (a quiet copy)
        or has not been told about it. Who can see a channel cannot be worked
        out without it."""
        connection = self._connection
        client = connection.client_or_none if connection is not None else None
        return client.get_guild(self._guild_id) if client is not None else None

    @staticmethod
    def _can_see(channel: Any, member: Any) -> bool:
        return bool(channel.permissions_for(member).view_channel)

    def _bridged_channels_in(self, guild: Any) -> list[Any]:
        """The guild's channels this bridge has rooms for. Never a thread: a
        thread's messages go to its parent channel's room, so a thread has no
        room, and a private thread's members could not be told from its
        parent's anyway."""
        channels = []
        for channel_id in self._bridged_channel_ids():
            if not channel_id.isdigit():
                continue
            channel = guild.get_channel(int(channel_id))
            if channel is not None:
                channels.append(channel)
        return channels

    async def dispatch_member_changes(self, changes: list[GuildMemberChange]) -> None:
        """People joined or left the server, or their roles changed: move them
        in or out of the rooms of the bridged channels this changes for them.

        Worked out from the guild's roles and channels already in memory, with
        no call to Discord. Only bridged channels are looked at, so nothing
        here creates a room. Someone who can see a channel is put in its room
        (a no-op for someone already there); someone whose roles no longer let
        them see it, or who left the server, is taken out (a no-op for
        someone Switch never put there).

        Joining the server puts someone in every public bridged channel at
        once, so those joins are quiet: written to history, waking no agent,
        as the start-up sync's are. A role change that lets someone see a
        channel is announced, as someone being added to it. At most
        `_LIVE_JOINS_MAX` people join rooms per batch; the rest join when
        they first post or at the next sync. Removals are never capped.
        """
        changes = [c for c in changes if c.guild_id == self._guild_id]
        if not changes:
            return
        guild = self._cached_guild()
        if guild is None:
            self._forget_members()
            return
        self._note_member_changes(guild, changes)
        channels = self._bridged_channels_in(guild)
        if not channels:
            return
        on_user_joined = self._on_user_joined
        joining = 0
        skipped = 0
        for change in changes:
            # The cap is on putting people in rooms only: taking out someone
            # who lost access always happens, or they would keep reading a
            # private room until the next sync.
            adds = False
            if change.kind != "leave" and any(
                self._can_see(channel, change.member) for channel in channels
            ):
                if joining >= _LIVE_JOINS_MAX:
                    skipped += 1
                else:
                    joining += 1
                    adds = True
            for channel in channels:
                try:
                    if change.kind != "leave" and self._can_see(channel, change.member):
                        if not adds or on_user_joined is None:
                            continue
                        await on_user_joined(
                            InboundUserJoin(
                                channel_id=str(channel.id),
                                channel_type=self._channel_type_of(channel),
                                external_user_id=str(change.user_id),
                                external_username=change.username,
                                channel_name=getattr(channel, "name", None),
                                quiet=change.kind == "join",
                            )
                        )
                    elif change.kind != "join":
                        await self._user_left(
                            InboundUserLeave(
                                channel_id=str(channel.id),
                                external_user_id=str(change.user_id),
                                external_username=change.username,
                            )
                        )
                except Exception:
                    logger.exception(
                        "Could not follow Discord user %s's %s in channel %s",
                        change.user_id,
                        change.kind,
                        channel.id,
                    )
        if skipped:
            logger.warning(
                "Discord guild %s had more than %d people gain access to bridged "
                "channels at once; %d more join rooms when they post or at the "
                "next sync",
                self._guild_id,
                _LIVE_JOINS_MAX,
                skipped,
            )

    def _note_member_changes(
        self, guild: Any, changes: list[GuildMemberChange]
    ) -> None:
        """Bring what was read about the guild's members up to date with
        these changes, rather than discarding it: on a busy server a change
        arrives every few seconds, and the start-up sync would otherwise
        read the whole server again for each channel."""
        snapshot = self._member_snapshot
        if snapshot is not None:
            read_at, viewers = snapshot
            for channel_id, people in viewers.items():
                channel = guild.get_channel(int(channel_id))
                for change in changes:
                    people.pop(str(change.user_id), None)
                    if (
                        change.kind != "leave"
                        and channel is not None
                        and self._can_see(channel, change.member)
                    ):
                        people[str(change.user_id)] = change.username
        for change in changes:
            self._member_lookups.pop(str(change.user_id), None)

    def dispatch_permission_change(self, channel_ids: set[int] | None) -> None:
        """Channel or role permissions changed in the guild: line up again the
        rooms of the bridged channels affected (every one, for a role)."""
        self._forget_members()
        bridged = self._bridged_channel_ids()
        targets = sorted(
            channel_id
            for channel_id in bridged
            if channel_ids is None
            or (channel_id.isdigit() and int(channel_id) in channel_ids)
        )
        self._resync_members(targets)

    def can_list_channel_members(
        self, channel_id: str, channel_type: str | None
    ) -> bool:
        """With the members intent, for a server small enough to read whole:
        the same conditions `list_channel_members` lists under."""
        connection = self._connection
        if connection is None or not connection.has_members_intent:
            return False
        guild = self._cached_guild()
        return guild is not None and (guild.member_count or 0) <= _MEMBER_LIST_MAX

    async def list_channel_members(
        self, channel_id: str, *, known_people: Collection[str] = ()
    ) -> ChannelMembers | None:
        """Everyone in the server who can see the channel, with the members
        intent; None without it, or for a server too big to read whole, where
        the bridge checks the people the room already has instead
        (`members_gone`).

        One read of the guild's members answers for every bridged channel in
        it for a while, so lining up a server's rooms reads its members once.
        A read that failed or timed out is an incomplete listing: it adds
        nobody and removes nobody.
        """
        connection = self._connection
        if connection is None or not connection.has_members_intent:
            return None
        guild = self._cached_guild()
        if guild is None:
            return None
        if (guild.member_count or 0) > _MEMBER_LIST_MAX:
            return None
        viewers = await self._channel_viewers(guild, channel_id)
        if viewers is None:
            return ChannelMembers(members={}, complete=False)
        return ChannelMembers(members=viewers, complete=True)

    async def _channel_viewers(
        self, guild: Any, channel_id: str
    ) -> dict[str, str] | None:
        """Who can see the channel, from the guild snapshot, read afresh when
        it is missing, stale or does not cover this channel. None when the
        guild's members could not be read."""
        async with self._member_snapshot_lock:
            snapshot = self._member_snapshot
            if (
                snapshot is not None
                and time.monotonic() - snapshot[0] < _MEMBER_SNAPSHOT_TTL
                and channel_id in snapshot[1]
            ):
                return snapshot[1][channel_id]
            channel = (
                guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
            )
            if channel is None:
                return None
            connection = self._require_connection()
            try:
                members = await connection.member_reads.run(
                    lambda: asyncio.wait_for(
                        guild.chunk(cache=False), timeout=_MEMBER_READ_TIMEOUT
                    )
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Could not read Discord guild %s's members to line up its rooms",
                    self._guild_id,
                    exc_info=True,
                )
                return None
            channels = {str(c.id): c for c in self._bridged_channels_in(guild)}
            channels[channel_id] = channel
            people = [m for m in members if not getattr(m, "bot", False)]
            viewers = {
                cid: {str(m.id): str(m.name) for m in people if self._can_see(c, m)}
                for cid, c in channels.items()
            }
            self._member_snapshot = (time.monotonic(), viewers)
            return viewers[channel_id]

    async def members_gone(
        self, channel_id: str, external_user_ids: Collection[str]
    ) -> set[str] | None:
        """Of the people a room has, those who left the server or can no
        longer see the channel: for checking rooms without the members intent,
        or in a server too big to read whole.

        People are asked about in batches of 100 over the Gateway, which needs
        no privileged intent, and each answer is reused for the guild's other
        channels for a while. Someone the batch did not find is confirmed gone
        one by one before they count, a few per check, so an empty answer for
        any other reason never empties a room. Someone who could not be asked
        about is not counted as gone.
        """
        guild = self._cached_guild()
        if guild is None or self._connection is None:
            return None
        channel = guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
        if channel is None:
            return None
        members = await self._look_up_members(
            guild, [i for i in external_user_ids if i.isdigit()]
        )
        gone: set[str] = set()
        for external_user_id, member in members.items():
            if member is None or not self._can_see(channel, member):
                gone.add(external_user_id)
        return gone

    async def _look_up_members(
        self, guild: Any, external_user_ids: list[str]
    ) -> dict[str, Any]:
        """Each person's Member, or None for someone confirmed not in the
        server. People whose answer is not known are left out."""
        now = time.monotonic()
        found: dict[str, Any] = {}
        unknown: list[str] = []
        for external_user_id in external_user_ids:
            cached = self._member_lookups.get(external_user_id)
            if cached is not None and now - cached[0] < _MEMBER_SNAPSHOT_TTL:
                found[external_user_id] = cached[1]
            else:
                unknown.append(external_user_id)
        connection = self._require_connection()
        absent: list[str] = []
        for start in range(0, len(unknown), _MEMBER_QUERY_BATCH):
            batch = unknown[start : start + _MEMBER_QUERY_BATCH]
            user_ids = [int(i) for i in batch]

            async def ask(user_ids: list[int] = user_ids) -> list[Any]:
                return await asyncio.wait_for(
                    guild.query_members(
                        user_ids=user_ids, limit=_MEMBER_QUERY_BATCH, cache=False
                    ),
                    timeout=_MEMBER_READ_TIMEOUT,
                )

            try:
                answered = await connection.member_reads.run(ask)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "Could not ask Discord about %d member(s) of guild %s",
                    len(batch),
                    self._guild_id,
                    exc_info=True,
                )
                continue
            by_id = {str(m.id): m for m in answered}
            for external_user_id in batch:
                member = by_id.get(external_user_id)
                if member is None:
                    absent.append(external_user_id)
                else:
                    found[external_user_id] = member
                    self._member_lookups[external_user_id] = (now, member)
        for external_user_id in absent[:_ABSENCE_CHECKS_PER_PASS]:
            try:
                member = await guild.fetch_member(int(external_user_id))
            except discord.NotFound as error:
                if error.code != _UNKNOWN_MEMBER_CODE:
                    continue
                member = None
            except Exception:
                logger.debug(
                    "Could not confirm whether Discord user %s left guild %s",
                    external_user_id,
                    self._guild_id,
                    exc_info=True,
                )
                continue
            found[external_user_id] = member
            self._member_lookups[external_user_id] = (now, member)
        return found

    def _require_connection(self) -> DiscordConnection:
        """The bridge's Gateway connection, or a loud error if it has none.

        A shared-delivery bridge is inert until it is attached to the shared
        connection; reaching an outbound path before that is a bug, and this
        surfaces it rather than letting the call no-op or crash obscurely.
        """
        if self._connection is None:
            raise RuntimeError(
                "this Discord bridge uses shared delivery and is not attached to "
                "the shared Gateway connection yet"
            )
        return self._connection

    def _require_client(self) -> discord.Client:
        return self._require_connection().client

    # ── Messaging ────────────────────────────────────────────────────────────

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        try:
            target = await self._get_channel(int(channel_id))
        except Exception:
            logger.exception("Cannot resolve Discord channel %s", channel_id)
            return None

        if self._channel_type_of(target) == "lobby":
            # DM channels have no webhooks, so no per-message identity — fall
            # back to a bot post with the agent name inlined.
            label = await self.agent_label_for_body(sender_name)
            labelled = f"**{label}**: {content}"
            dm_mentions = self._mentions_allowed(labelled, everyone=False)
            return await self._send_chunked(
                labelled,
                lambda part: target.send(
                    part,
                    suppress_embeds=True,
                    allowed_mentions=dm_mentions,
                ),
                where=f"DM {channel_id}",
            )

        thread: Any = None
        if thread_root_id:
            try:
                thread = await self._ensure_thread(int(channel_id), thread_root_id)
            except Exception:
                logger.exception(
                    "Failed to resolve Discord thread for root %s — posting at channel root",
                    thread_root_id,
                )

        try:
            webhook = await self._get_webhook(int(channel_id))
        except discord.HTTPException as e:
            logger.error(
                "Failed to resolve webhook for Discord channel %s: %s", channel_id, e
            )
            return None

        kwargs: dict[str, Any] = {}
        if thread is not None:
            kwargs["thread"] = thread
        # Resolved once here rather than inside the send callback: that callback
        # is synchronous, and a chunked message would otherwise re-resolve per
        # chunk and could split one message across two different avatars.
        agent = await self.agent_rendering(sender_name)
        identity = _WebhookIdentity(agent.field_label, sender_name)
        allowed_mentions = self._mentions_allowed(content, everyone=room_wide_mention)
        return await self._send_chunked(
            content,
            lambda part: identity.send(
                webhook,
                {
                    "content": part,
                    "avatar_url": agent.icon_url,
                    "suppress_embeds": True,
                    "allowed_mentions": allowed_mentions,
                    "wait": True,
                    **kwargs,
                },
            ),
            where=f"channel {channel_id}",
        )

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
        """The card as embeds and buttons (`ui_spec_to_message`) under
        `fallback_text` as the message's content: the content is what a
        notification previews and the only part of a message whose mentions
        notify, so it stays even where it repeats the card. Raises before
        posting (`CardRejectedError`) when the card or the text does not fit
        one Discord message, or Discord refuses it, so the caller posts the
        text alone."""
        with _card_refusals():
            target = await self._get_channel(int(channel_id))
            lobby = self._channel_type_of(target) == "lobby"
            content = (
                f"**{await self.agent_label_for_body(sender_name)}**: {fallback_text}"
                if lobby
                else fallback_text
            )
            if len(content) > MAX_MESSAGE:
                raise CardRejectedError(
                    f"the card's text is {len(content)} characters, over Discord's "
                    f"{MAX_MESSAGE}"
                )
            allowed_mentions = self._mentions_allowed(
                content, everyone=room_wide_mention
            )
            presses = self._on_interaction is not None
            if lobby:
                # The bot's own message, which may always carry buttons.
                embeds, view = _render_card(spec, interactive=presses)
                sent = await target.send(
                    content,
                    embeds=embeds,
                    allowed_mentions=allowed_mentions,
                    **({} if view is None else {"view": view}),
                )
                return f"{sent.channel.id}:{sent.id}"

            webhook = await self._get_webhook(int(channel_id))
            embeds, view = _render_card(
                spec, interactive=presses and webhook.id in self._owned_webhooks
            )
            payload: dict[str, Any] = {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "wait": True,
            }
            if view is not None:
                payload["view"] = view
            if thread_root_id:
                try:
                    payload["thread"] = await self._ensure_thread(
                        int(channel_id), thread_root_id
                    )
                except Exception:
                    logger.exception(
                        "Failed to resolve Discord thread for root %s — posting at channel root",
                        thread_root_id,
                    )
            agent = await self.agent_rendering(sender_name)
            payload["avatar_url"] = agent.icon_url
            sent = await _WebhookIdentity(agent.field_label, sender_name).send(
                webhook, payload
            )
            return f"{sent.channel.id}:{sent.id}"

    async def settle_card_press(
        self,
        interaction: InboundInteraction,
        label: str,
        *,
        author: str,
        spec: UISpec,
        body: str,
    ) -> None:
        """Take every answering button off the card and say who chose what; a
        card takes one answer, so only link buttons stay. Edited through the
        press itself, which reaches a webhook's message and the bot's alike."""
        ref = interaction.message_ref
        press = self._pressed_cards.get(ref) if ref is not None else None
        if press is None or press.message is None:
            logger.warning(
                "Cannot mark the card press in %s as done: no press is held for "
                "message %s, so its buttons stay pressable",
                interaction.channel_id,
                ref,
            )
            return
        message = press.message
        view = discord.ui.View.from_message(message, timeout=None)
        for item in list(view.children):
            if getattr(item, "url", None) is None:
                view.remove_item(item)
        view.stop()
        # In the last embed's footer rather than an embed of its own, which
        # could take the card over Discord's embed count.
        *embeds, last = message.embeds or [discord.Embed()]
        footer = settled_notice(interaction.sender_display_name, label)
        try:
            await press.edit_original_response(
                embeds=[*embeds, last.copy().set_footer(text=footer)],
                view=view,
            )
        except (discord.HTTPException, ValueError) as error:
            logger.warning(
                "Discord refused to mark the card press on %s as done (%s), so "
                "its buttons stay pressable",
                ref,
                error,
            )

    async def _send_chunked(
        self,
        content: str,
        send: Callable[[str], Awaitable[Any]],
        *,
        where: str,
    ) -> str | None:
        """Post `content` as however many messages Discord's 2,000-char cap needs.

        Returns the ref of the FIRST message. That is the one the bridge maps
        the room event to, so a reply threads under the start of what was
        said rather than its tail, and a thread created from it opens where the
        message begins.

        `None` when not even the first part was taken. A later part failing
        leaves the message *visibly* truncated rather than silently so: what
        was posted stays, a short notice says the rest did not make it, and
        `MessagePartlySent` is raised.
        """
        chunks = chunk_message(content)
        first_ref: str | None = None

        for index, chunk in enumerate(chunks):
            try:
                sent = await send(chunk)
            except discord.HTTPException as e:
                logger.error(
                    "Failed to send part %d of %d to Discord %s: %s",
                    index + 1,
                    len(chunks),
                    where,
                    e,
                )
                if first_ref is None:
                    return None
                await self._note_truncation(send, index, len(chunks))
                raise MessagePartlySent(
                    platform="Discord",
                    first_ref=first_ref,
                    delivered=index,
                    total=len(chunks),
                ) from e
            if first_ref is None:
                first_ref = f"{sent.channel.id}:{sent.id}"

        return first_ref

    @staticmethod
    async def _note_truncation(
        send: Callable[[str], Awaitable[Any]], delivered: int, total: int
    ) -> None:
        try:
            await send(
                f"⚠️ Only {delivered} of {total} parts of this message could be "
                "delivered — the rest was rejected by Discord."
            )
        except discord.HTTPException:
            logger.exception(
                "Failed to post the Discord notice that a message is missing its "
                "last %d parts; nothing in the channel says it is cut short",
                total - delivered,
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
        """Relay a file into a Discord channel under the agent's identity.

        Unlike Slack/Mattermost, a Discord webhook post carries both a
        per-message username/avatar override AND a file, so the attachment
        renders under the agent's name and icon exactly like a normal message
        (with the image preview intact — embeds are not suppressed). DM
        ("lobby") channels have no webhook, so the file posts as the bot with
        the agent name inlined, mirroring send_message. Falls back to the base
        text notice on failure so the attachment is never silently dropped.

        A caption over Discord's message limit is posted first as a message of
        its own, split as any message is, and the file follows without one.
        The ref is then the caption's, where the post begins.
        """
        try:
            target = await self._get_channel(int(channel_id))
        except Exception:
            logger.exception("Cannot resolve Discord channel %s", channel_id)
            return await super().send_attachment(
                channel_id,
                sender_name,
                filename,
                mimetype,
                data,
                caption,
                thread_root_id,
            )

        body = self.translate_outbound(caption) if caption else ""
        # A file's message takes no more text than any other, and is not split.
        lobby = self._channel_type_of(target) == "lobby"
        label = await self.agent_label_for_body(sender_name) if lobby else ""
        caption_ref: str | None = None
        if len(f"**{label}**: {body}" if lobby else body) > MAX_MESSAGE:
            caption_ref = await self.send_message(
                channel_id, sender_name, body, thread_root_id
            )
            body, caption = "", None

        if lobby:
            content = f"**{label}**: {body}" if body else f"**{label}**"
            try:
                msg = await target.send(
                    content,
                    file=discord.File(io.BytesIO(data), filename=filename),
                    allowed_mentions=self._mentions_allowed(content, everyone=False),
                )
                return caption_ref or f"{msg.channel.id}:{msg.id}"
            except discord.HTTPException as e:
                too_large = e.code == _FILE_TOO_LARGE_CODE
                logger.log(
                    logging.WARNING if too_large else logging.ERROR,
                    "Failed to send attachment '%s' (%d bytes) to Discord DM %s: %s",
                    filename,
                    len(data),
                    channel_id,
                    e,
                    exc_info=not too_large,
                )
                note_ref = await super().send_attachment(
                    channel_id,
                    sender_name,
                    filename,
                    mimetype,
                    data,
                    caption,
                    thread_root_id,
                )
                return caption_ref or note_ref

        thread: Any = None
        if thread_root_id:
            try:
                thread = await self._ensure_thread(int(channel_id), thread_root_id)
            except Exception:
                logger.exception(
                    "Failed to resolve Discord thread for root %s — posting attachment at channel root",
                    thread_root_id,
                )

        try:
            webhook = await self._get_webhook(int(channel_id))
            kwargs: dict[str, Any] = {}
            if thread is not None:
                kwargs["thread"] = thread
            agent = await self.agent_rendering(sender_name)
            identity = _WebhookIdentity(agent.field_label, sender_name)
            sent: Any = await identity.send_rebuilding(
                webhook,
                lambda: {
                    "content": body,
                    "avatar_url": agent.icon_url,
                    "file": discord.File(io.BytesIO(data), filename=filename),
                    "allowed_mentions": self._mentions_allowed(body, everyone=False),
                    "wait": True,
                    **kwargs,
                },
            )
            return caption_ref or f"{sent.channel.id}:{sent.id}"
        except discord.HTTPException as e:
            # Too large is the sender's file, and the note below tells the room.
            logger.log(
                logging.WARNING if e.code == _FILE_TOO_LARGE_CODE else logging.ERROR,
                "Failed to send attachment '%s' (%d bytes) to Discord channel %s: %s",
                filename,
                len(data),
                channel_id,
                e,
            )
            note_ref = await super().send_attachment(
                channel_id,
                sender_name,
                filename,
                mimetype,
                data,
                caption,
                thread_root_id,
            )
            return caption_ref or note_ref

    def slash_invite_hint(self, channel_id: str) -> str:
        # Discord declares each argument as its own named field, so the option
        # name is part of the invocation. Read from the registry the commands
        # are registered from, so a renamed argument cannot leave this stale.
        option = COMMANDS_BY_NAME["invite-agent"].args_spec[0].name
        return f"`/invite-agent {option}:agent-name` — the Discord slash command"

    async def account_unlinkable_reason(self, external_user_id: str) -> str | None:
        # Other bots and webhooks are bridged like people (see `_on_message`),
        # and the id alone does not say which is which.
        client = self._require_client()
        try:
            user = await client.fetch_user(int(external_user_id))
        except (ValueError, discord.NotFound):
            return (
                "This isn't a Discord user's account. It may be a webhook, which "
                "anyone holding its URL posts as."
            )
        except discord.HTTPException as e:
            raise RuntimeError(
                f"Could not ask Discord about account {external_user_id}: {e}"
            ) from e
        if user.bot or user.system:
            return "This is a Discord bot's account, which whoever runs it posts as."
        return None

    @classmethod
    def typed_command(
        cls, name: str, argument: str, connection_config: Mapping[str, object]
    ) -> str:
        if connection_config.get("event_delivery") != "shared":
            return f"!{name} {argument}"
        # The shared connection is not given message text, so only the slash
        # command reaches Switch. Discord names each argument as its own field.
        return slash_form(name, argument)

    @classmethod
    def link_code_instructions(
        cls, code: str, connection_config: Mapping[str, object]
    ) -> str:
        option = COMMANDS_BY_NAME["link-account"].args_spec[0].name
        slash = f"`/link-account {option}:{code}`"
        if connection_config.get("event_delivery") == "shared":
            # The shared connection is not given message text, so a typed
            # `!link-account` never reaches Switch; the slash command does.
            return f"Run {slash} from that account in a server channel Switch is in."
        return (
            f"Run {slash} from that account in a server channel Switch is in, "
            f"or post `!link-account {code}` there."
        )

    @classmethod
    def unlink_account_instructions(
        cls, name: str, connection_config: Mapping[str, object]
    ) -> str:
        option = COMMANDS_BY_NAME["unlink-account"].args_spec[0].name
        return f"run `/unlink-account {option}:{name}` in a server channel Switch is in"

    def _hears_only_mentions(self) -> bool:
        """Whether Discord withholds a server message's text from this bridge
        unless it mentions the bot or replies to one of the bot's own posts.

        So it is for the distributed app's shared connection while it goes
        without the message-content intent (`discord_app_message_content`).
        A typed `!command`, a mention of an agent's role and a reply to an
        agent's message (a webhook's post, not the bot's) then arrive with no
        text, and what reaches Switch is a message that mentions the bot and
        a slash command."""
        return not self._require_connection().has_message_content_intent

    def _app_mention(self) -> str:
        return self.render_app_mention(str(self._require_connection().bot_user_id))

    async def sees_only_replies_and_commands(self, channel_id: str) -> bool:
        return self._hears_only_mentions()

    async def agent_greeting(
        self, channel_id: str, agent_name: str, greeting: str
    ) -> str:
        """The greeting, and where to find what the agent did once its line
        has gone (`removes_finished_status`): the one place a channel is told
        about the Apps menu. Where Discord shows the bridge only messages that
        mention the bot, a mention of the agent's role alone arrives empty, so
        the greeting says to mention the bot with it."""
        if not self._hears_only_mentions():
            return f"{greeting} {_GREETING_HINT}"
        app = self._app_mention()
        return (
            f"Hi! Switch only sees messages here that mention {app}, so mention "
            f"{app} and @{agent_name} together when you need me. {_GREETING_HINT}"
        )

    def replies_and_commands_hint(self) -> str:
        app = self._app_mention()
        return (
            f"Switch only sees messages here that mention {app}, so once an "
            f"agent is in the room, mention {app} together with the agent's "
            "@name to talk to it."
        )

    def lobby_notice(self, command: str) -> str:
        """Discord has no Start, and the bot writes here itself: link prompts
        and private notices about a message. Only a bridge with its own
        connection hears a direct message at all; the shared connection asks
        Discord for none."""
        return (
            "👋 I only send notices and link prompts here: agents don't answer "
            "direct messages. To talk to one, @-mention it in a channel of a "
            "server Switch is in."
        )

    async def answer_command(self, command: InboundCommand, text: str) -> None:
        """Answer an account command where only its sender sees it.

        A slash command was acknowledged privately and held under its
        `reply_ref` (`_run_account_command`), and is answered in a follow-up to
        it. A command typed with `!` has none, and nothing but an interaction
        gives a bot a private reply in a channel, so it is answered in the
        channel, as is a slash command whose follow-up Discord refuses.
        """
        if command.reply_ref is not None:
            interaction = self._held_commands.pop(command.reply_ref, None)
            if interaction is None:
                logger.warning(
                    "The Discord slash command /%s is no longer waiting on its "
                    "answer, so it is answered in the channel instead.",
                    command.command,
                )
            else:
                answer = self.translate_outbound(text)
                try:
                    await interaction.followup.send(
                        answer,
                        ephemeral=True,
                        suppress_embeds=True,
                        allowed_mentions=self._mentions_allowed(answer, everyone=False),
                    )
                    return
                except discord.HTTPException as e:
                    logger.warning(
                        "Discord would not carry the answer to /%s (%s), so it "
                        "is answered in the channel instead.",
                        command.command,
                        e,
                    )
        await super().answer_command(command, text)

    def direct_prompt_unavailable(self) -> str | None:
        try:
            self._require_client()
        except RuntimeError:
            return "Switch's Discord bot isn't connected right now, so use the code instead."
        return None

    async def send_direct_prompt(
        self, external_user_id: str, prompt: DirectPrompt
    ) -> str:
        """Message one person from the bot, in its own direct conversation
        with them.

        Discord lets a bot open one with anyone who shares a server with it
        and accepts direct messages from that server's members. Each button
        names this bridge's server as well as the prompt (`_prompt_id`). The
        view is stopped before it is sent, for the reason `_controls` gives: a
        press is read off its id rather than off a view held in memory, which
        is what lets a prompt outlive a restart.
        """
        client = self._require_client()
        view = discord.ui.View(timeout=None)
        for position, label in enumerate(prompt.labels, start=1):
            view.add_item(
                discord.ui.Button(
                    label=label,
                    custom_id=_prompt_id(self._guild_id, prompt.token, position),
                    style=discord.ButtonStyle.danger
                    if position == len(prompt.labels)
                    else discord.ButtonStyle.secondary,
                )
            )
        view.stop()
        try:
            user = await client.fetch_user(int(external_user_id))
            channel = await user.create_dm()
            body = self.translate_outbound(prompt.text)
            message = await channel.send(
                body,
                view=view,
                suppress_embeds=True,
                allowed_mentions=self._mentions_allowed(body, everyone=False),
            )
        except (ValueError, discord.NotFound) as e:
            raise DirectMessageUnavailable(
                "Discord couldn't find this account, so use the code instead."
            ) from e
        except discord.Forbidden as e:
            raise DirectMessageUnavailable(
                "Discord won't let Switch message this account. It may not "
                "accept direct messages from server members, or may no longer "
                "share a server with Switch, so use the code instead."
            ) from e
        return f"{channel.id}:{message.id}"

    def direct_prompt_link(self, message_ref: str) -> str | None:
        """The message itself: Discord links a direct message under `@me`."""
        channel_id, _, message_id = message_ref.partition(":")
        return f"https://discord.com/channels/@me/{channel_id}/{message_id}"

    async def settle_direct_prompt(self, message_ref: str, text: str) -> None:
        channel_id, message_id = self._parse_message_ref(message_ref)
        try:
            channel = self._require_client().get_partial_messageable(
                int(channel_id), type=discord.ChannelType.private
            )
            settled = self.translate_outbound(text)
            await channel.get_partial_message(int(message_id)).edit(
                content=settled,
                view=None,
                allowed_mentions=self._mentions_allowed(settled, everyone=False),
            )
        except Exception as e:
            logger.warning(
                "Could not replace Discord prompt %s: %s. It was answered: %s",
                message_ref,
                e,
                text,
            )

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
        drawn: str | None = None,
    ) -> str | None:
        if content.startswith(HELP_HEADING):
            # The commands are the same everywhere; where a turn's activity is
            # once its line has gone is Discord's alone.
            content = f"{content}\n\n**To see what an agent did**: {_APPS_MENU_HINT}."
        # Renders its own body: every caller of `admin_message` passes Switch
        # Markdown, so the conversion belongs here rather than at each of
        # them — one of them forgetting is how a notice reached a chat with
        # its markup showing.
        target = await self._admin_target(channel_id, thread_root_id)
        if target is None:
            return None
        body = self._admin_body(self._admin_text(content), drawn)
        mentions = self._mentions_allowed(body, everyone=False)
        return await self._send_chunked(
            body,
            lambda part: target.send(
                part, suppress_embeds=True, allowed_mentions=mentions
            ),
            where=f"channel {channel_id}",
        )

    async def _admin_target(self, channel_id: str, thread_root_id: str | None) -> Any:
        """Where an admin/system message goes: the channel, or the thread of
        `thread_root_id`; None, logged, when Discord gives neither. It posts
        as the bot application itself — no webhook username override — so it
        reads as the platform speaking, not an agent."""
        try:
            target = await self._get_channel(int(channel_id))
            if thread_root_id:
                try:
                    target = await self._ensure_thread(int(channel_id), thread_root_id)
                except Exception:
                    logger.exception(
                        "Failed to resolve Discord thread for admin message — posting at channel root"
                    )
        except (discord.HTTPException, RuntimeError) as e:
            logger.error(
                "Failed to post admin message to Discord channel %s: %s",
                channel_id,
                e,
            )
            return None
        return target

    def _admin_text(self, content: str) -> str:
        """An admin/system message's Switch Markdown, rendered for Discord."""
        if self._hears_only_mentions():
            # A typed `!command` never reaches Switch here, so `!help` and
            # every notice name the slash command instead.
            content = slash_forms_in(content)
        return self.translate_outbound(content)

    def _admin_card_body(self, content: str, expires_at: datetime | None) -> str:
        """An admin card's text, ending with when it expires, which Discord
        shows relative to each reader's now."""
        body = self._admin_text(content)
        if expires_at is None:
            return body
        return f"{body} · expires <t:{int(expires_at.timestamp())}:R>"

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
        """The notice as the bot's own message with the card's buttons under
        it and no embed, worded as `admin_message` words it. Where the bridge
        takes no presses, or the notice does not fit one message, or Discord
        refuses the buttons, it goes as `fallback`, which says what to type
        instead."""
        body = self._admin_card_body(content, expires_at)
        if self._on_interaction is None or len(body) > MAX_MESSAGE:
            return await self.admin_message(channel_id, fallback, thread_root_id)
        target = await self._admin_target(channel_id, thread_root_id)
        if target is None:
            return None
        try:
            with _card_refusals():
                _embeds, view = _render_card(spec, interactive=True)
                sent = await target.send(
                    body,
                    suppress_embeds=True,
                    allowed_mentions=self._mentions_allowed(body, everyone=False),
                    **({} if view is None else {"view": view}),
                )
        except CardRejectedError as error:
            logger.warning(
                "Discord refused the buttons on a notice in %s (%s); posting its text",
                channel_id,
                error,
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        return f"{sent.channel.id}:{sent.id}"

    def draws_admin_cards(self) -> bool:
        return self._on_interaction is not None

    def opens_secret_forms(self) -> bool:
        return self._on_interaction is not None

    async def open_secret_form(
        self, interaction: InboundInteraction, form: SecretForm
    ) -> None:
        """The modal as the first response to the press, which
        `_handle_interaction` left unanswered for it."""
        pressed = self._pressed_cards.get(interaction.message_ref or "")
        if pressed is None:
            raise RuntimeError("The press to open a secret form for is gone.")
        await pressed.response.send_modal(secret_modal(form))

    async def _handle_secret_submission(self, interaction: discord.Interaction) -> None:
        """A submitted secret form, handed on with the value as a
        `SecretStr` and answered privately in a follow-up. Acknowledged
        first: sealing and storing it is not bounded by Discord's three
        seconds."""
        data: dict[str, Any] = dict(interaction.data or {})
        custom_id = str(data.get("custom_id") or "")
        if not custom_id.startswith(SECRET_FORM_PREFIX):
            return
        if self._on_secret_answer is None:
            logger.warning("A Discord secret form arrived with nowhere to go")
            return
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.HTTPException:
            logger.exception(
                "Discord would not accept the acknowledgement of a secret form, "
                "so it was not given."
            )
            return
        fields = submitted_fields(list(data.get("components") or []))
        channel = interaction.channel
        parent_id = getattr(channel, "parent_id", None)
        notices: list[str] = []
        held = _PRESS_NOTICE.set(notices)
        try:
            await self._on_secret_answer(
                InboundSecretAnswer(
                    channel_id=str(
                        parent_id
                        if parent_id is not None
                        else getattr(channel, "id", "")
                    ),
                    sender_id=str(interaction.user.id),
                    sender_name=str(interaction.user.name),
                    thread_ref=None,
                    request_id=custom_id.removeprefix(SECRET_FORM_PREFIX),
                    value=SecretStr(fields.get("value", "")),
                )
            )
        finally:
            _PRESS_NOTICE.reset(held)
        if notices:
            await self._tell_presser(interaction, notices[0])

    async def update_admin_card(
        self,
        channel_id: str,
        message_ref: str,
        content: str,
        spec: UISpec | None,
        expires_at: datetime | None,
    ) -> None:
        """Rewrite the bot's notice as `content`, with the buttons of `spec`
        or none."""
        location_id, message_id = self._parse_message_ref(message_ref)
        body = self._admin_card_body(content, expires_at)
        if not message_id or len(body) > MAX_MESSAGE:
            logger.warning(
                "Cannot update the notice %s in %s: %s, so it stays as it was",
                message_ref,
                channel_id,
                "its reference names no message"
                if not message_id
                else "its new text does not fit one message",
            )
            return
        try:
            view = _render_card(spec, interactive=True)[1] if spec is not None else None
            target = await self._get_channel(int(location_id or channel_id))
            message = await target.fetch_message(int(message_id))
            await message.edit(
                content=body,
                view=view,
                allowed_mentions=self._mentions_allowed(body, everyone=False),
            )
        except (discord.HTTPException, RuntimeError, CardRejectedError) as error:
            logger.warning(
                "Discord refused to update the notice %s in %s (%s), so it stays "
                "as it was",
                message_ref,
                channel_id,
                error,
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
        """A direct message from the bot, naming the channel the message was
        posted in, split over several if it is past Discord's length cap.
        Discord refuses it when the person does not accept direct messages
        from members of the server, and that refusal is raised as
        `PrivateNoticeRefused`."""
        client = self._require_client()
        user = client.get_user(int(user_id)) or await client.fetch_user(int(user_id))
        body = (
            f"About your message in <#{channel_id}>:\n"
            f"{self.translate_outbound(content)}"
        )
        mentions = self._mentions_allowed(body, everyone=False)
        try:
            for chunk in chunk_message(body):
                await user.send(
                    chunk,
                    suppress_embeds=True,
                    allowed_mentions=mentions,
                )
        except discord.Forbidden as refused:
            raise PrivateNoticeRefused(str(refused)) from refused

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        location_id, message_id = self._parse_message_ref(message_ref)
        if not message_id:
            logger.error("Cannot update message: invalid message ref %s", message_ref)
            return

        kwargs: dict[str, Any] = {}
        if location_id and location_id != channel_id:
            kwargs["thread"] = discord.Object(id=int(location_id))
        try:
            webhook = await self._get_webhook(int(channel_id))
            await webhook.edit_message(
                int(message_id),
                content=new_content,
                allowed_mentions=self._mentions_allowed(new_content, everyone=False),
                **kwargs,
            )
            return
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            logger.error("Failed to update Discord message %s: %s", message_ref, e)
            return

        # Not a message of our webhook — e.g. an admin (bot) post: edit via
        # the bot's own message object instead.
        try:
            target = await self._get_channel(int(location_id or channel_id))
            msg = await target.fetch_message(int(message_id))
            await msg.edit(
                content=new_content,
                allowed_mentions=self._mentions_allowed(new_content, everyone=False),
            )
        except discord.HTTPException as e:
            logger.error("Failed to update Discord message %s: %s", message_ref, e)

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        location_id, message_id = self._parse_message_ref(message_ref)
        if not message_id:
            logger.error("Cannot delete message: invalid message ref %s", message_ref)
            return

        # Agent posts are authored by the channel webhook, not the bot, so the
        # bot may only remove them with Manage Messages. Delete through the
        # webhook that sent it, mirroring update_message, and keep the bot path
        # for messages the bot really did post (admin notices, DM fallbacks).
        kwargs: dict[str, Any] = {}
        if location_id and location_id != channel_id:
            kwargs["thread"] = discord.Object(id=int(location_id))
        try:
            webhook = await self._get_webhook(int(channel_id))
            await webhook.delete_message(int(message_id), **kwargs)
            return
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            logger.error("Failed to delete Discord message %s: %s", message_ref, e)
            return

        try:
            target = await self._get_channel(int(location_id or channel_id))
            await target.get_partial_message(int(message_id)).delete()
        except discord.HTTPException as e:
            logger.error("Failed to delete Discord message %s: %s", message_ref, e)

    # ── Typing ───────────────────────────────────────────────────────────────

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        if not is_typing:
            # Discord's typing indicator is a one-shot (~10s) trigger with no
            # cancel API; it simply expires.
            return
        try:
            target = await self._get_channel(int(channel_id))
            await target.typing()
        except Exception:
            logger.exception(
                "Failed to trigger typing in Discord channel %s", channel_id
            )

    # ── SDK session publication ──────────────────────────────────────────────

    def rich_fallback_limit(self) -> int:
        return MAX_MESSAGE

    def rich_fallback_text(self, content: RichContent) -> str:
        """What a publication says with nothing resolved against the guild.

        The same renderers `post_rich` uses, without the mention, the
        responder's handle or the DM name prefix — each of which needs
        something looked up. This is the string that travels in a
        `RichContentFailed`, where the lookups would be decorating a message
        nobody is going to see.

        It is also drawn as if no buttons were possible, and that half is not
        cosmetic. A card whose options are carried by buttons stops listing
        them in its body; the caller forwards a failure's text as an ordinary
        message, which has no buttons under it. Reporting a refusal with the
        drawing that went on the post would ask for a choice it had stopped
        printing.
        """
        return self._draw(
            content,
            mention=None,
            responder=None,
            prefix="",
            controls=False,
            menu=False,
            stopping=False,
        ).text

    def _draw(
        self,
        content: RichContent,
        *,
        mention: str | None,
        responder: str | None,
        prefix: str,
        controls: bool,
        menu: bool,
        stopping: bool,
    ) -> Drawn:
        escape = self._rich_escape
        limit = max(1, self.rich_fallback_limit() - len(prefix))
        markup = self.rich_markup()
        if isinstance(content, TurnActivity):
            # Charged to the same budget as the status it follows: a message
            # that just fits, plus a line saying it reached nobody, is a
            # message Discord refuses. The note under a queued turn's stop
            # control is charged the same way, and for the same reason.
            lines = []
            if stopping and content.turn.status == "queued":
                lines.append(INTERRUPT_QUEUED_NOTE)
            if content.notify_unreachable:
                lines.append(self.unnotified_notice())
            tail = "".join(f"\n{line}" for line in lines)
            room = max(1, limit - len(tail))
            if content.error_summary:
                body = turn_status(
                    content.items,
                    content.turn,
                    escape=escape,
                    limit=room,
                    markup=markup,
                    elapsed_seconds=content.elapsed_seconds,
                    mention=mention,
                    error_summary=content.error_summary,
                    cancel_command=content.cancel_command,
                    tool_detail=True,
                )
            else:
                ended = content.turn.status in TURN_ENDED
                line = turn_line(
                    content.items,
                    content.turn,
                    markup=markup,
                    escape=escape,
                    limit=max(1, room - len(_SUBTEXT)),
                    clock=_turn_clock(content.elapsed_seconds, ended=ended),
                    awaiting=content.awaiting,
                )
                if ended:
                    # A finished turn steps back into small grey text: it is
                    # the record of the turn now, not something to watch. The
                    # mark only works at the start of a line, so it goes
                    # before a DM's name prefix too.
                    return Drawn(
                        text=f"{_SUBTEXT}{prefix}{line}{tail}", answerable=False
                    )
                body = line
            return Drawn(text=f"{prefix}{body}{tail}", answerable=False)
        if content.request.state in ("resolved", "closed"):
            record = request_record(
                content.request,
                content.reference,
                escape=escape,
                limit=max(1, limit - len(_SUBTEXT)),
                markup=markup,
                responder=responder,
            )
            # Settled, it is a record like a finished turn, in the same grey.
            return Drawn(text=f"{_SUBTEXT}{prefix}{record}", answerable=False)
        # The mention goes on its own line rather than in front of the heading:
        # a card is a block, and a handle wedged before "**Permission needed**"
        # reads as part of the heading.
        lead = f"{mention}\n" if mention else ""
        tail = f"\n{self.unnotified_notice()}" if content.notify_unreachable else ""
        drawn = render_request(
            content.request,
            content.reference,
            escape=escape,
            limit=max(1, limit - len(lead) - len(tail)),
            markup=markup,
            responder=responder,
            unavailable_reason=content.unavailable_reason,
            control_label_limit=_MAX_BUTTON_LABEL if controls else None,
            tick_menu=menu,
        )
        return replace(drawn, text=f"{prefix}{lead}{drawn.text}{tail}")

    def _render_rich(
        self, content: RichContent, *, prefix: str, controls: bool
    ) -> tuple[str, discord.ui.View | None]:
        """Draw `content` for one place on Discord, with the buttons it earns.

        `prefix` is the inlined agent name a DM needs and a guild channel does
        not: a webhook message carries its sender's name and face, and a bot
        post in a DM carries the bot's, so there the name goes in the body the
        way `send_message` puts it there, charged to the same 2,000 characters
        as everything else.

        `controls` is whether buttons are possible where this is going at all —
        false for a channel whose publication webhook this application does not
        own, since Discord drops components from one it does not. Whether this
        particular drawing gets any is decided below.
        """
        responder = (
            self._mention(content.responder_external_id)
            if isinstance(content, RequestCard)
            else None
        )
        offered = self._offered(content) if controls else []
        picks = self._picks(content) if controls else []
        stopping = self._interrupt_turn(content) if controls else None
        drawn = self._draw(
            content,
            mention=self._mention(content.notify_external_id),
            responder=responder,
            prefix=prefix,
            controls=bool(offered),
            menu=bool(picks),
            stopping=stopping is not None,
        )
        return drawn.text, self._controls(
            content, drawn, offered, picks, stopping, controls=controls
        )

    def _picks(self, content: RichContent) -> list[Control]:
        """The options this card would put in a menu to tick several of.

        For the one question buttons cannot answer: the kind that takes as
        many options as apply. Discord's select menu holds twenty-five, and a
        longer list gets no menu rather than the first twenty-five, for the
        reason a card with too many buttons gets none.
        """
        if not isinstance(content, RequestCard) or self._on_interaction is None:
            return []
        picks = offered_picks(content.request)
        if len(picks) > _MAX_MENU_OPTIONS:
            logger.warning(
                "Request %s offers %d options, more than the %d a Discord menu "
                "holds, so its card is answerable by typing only.",
                content.request.request_id,
                len(picks),
                _MAX_MENU_OPTIONS,
            )
            return []
        return picks

    def _offered(self, content: RichContent) -> list[Control]:
        """The options this card would put on buttons, before it is drawn.

        Asked first because the answer changes the body: an option a button
        says in full is one the body stops repeating, and a card with no
        buttons has to print them all. A card with more options than Discord's
        five-by-five grid holds gets none of them rather than the first
        twenty-five, since a reader offered some of the choices would take the
        absence of the rest for the whole list.
        """
        if not isinstance(content, RequestCard) or self._on_interaction is None:
            return []
        offered = offered_controls(content.request)
        if len(offered) > _MAX_BUTTONS:
            logger.warning(
                "Request %s offers %d options, more than the %d Discord will "
                "show as buttons, so its card is answerable by typing only.",
                content.request.request_id,
                len(offered),
                _MAX_BUTTONS,
            )
            return []
        return offered

    def _interrupt_turn(self, content: RichContent) -> str | None:
        """The turn a stop control on this drawing would end, or None for none.

        Three things have to be true. There has to be something to stop, which
        the publication decides and puts in the content — one value for the
        whole session, so a queued turn's message offers to stop the running
        turn in front of it. The turn this message is about has to be unfinished,
        because a status kept as the record of a turn that ended is not a place
        to offer stopping anything. And a press has to have somewhere to land.

        The last check is the length, and it is the reason this returns the id
        rather than a flag: Discord allows a hundred characters in a component
        id, a provider chooses how long its turn ids are, and a button whose
        press Discord would refuse to carry is worse than no button, because
        `!interrupt` is still there and a reader who can see a control does not
        type one.
        """
        if not isinstance(content, TurnActivity) or self._on_interaction is None:
            return None
        turn_id = content.interrupt_turn_id
        if turn_id is None or content.turn.status in TURN_ENDED:
            return None
        written = len(_interrupt_id(turn_id))
        if written > _MAX_CUSTOM_ID:
            logger.warning(
                "Not offering the stop control on Discord for turn %s: its "
                "press would carry %d characters and Discord allows %d. The "
                "typed command still stops it.",
                turn_id[:64],
                written,
                _MAX_CUSTOM_ID,
            )
            return None
        return turn_id

    def _controls(
        self,
        content: RichContent,
        drawn: Drawn,
        offered: list[Control],
        picks: list[Control],
        stopping: str | None,
        *,
        controls: bool,
    ) -> discord.ui.View | None:
        """The card's options as buttons, or nothing where a press cannot land.

        Nothing at all is the ordinary answer: a status has no options, a
        settled card has none left, and a card that cannot be answered where it
        is showing says so — a live control under that sentence is an
        invitation to the refusal it just explained. Since every redraw builds
        this again, the buttons come off a card at the moment it stops being
        pressable, without anything having to remember that it once had them.

        Whether the drawing earned them comes from `drawn`, not from reading
        the request a second time. A long detail or a clipped option leaves a
        body the reader cannot decide from, and only the renderer that cut it
        knows that. A press would still resolve against the saved form and
        settle the request — so the whole of the protection is not offering the
        button.

        A truncated *label* is not that case. `_MAX_BUTTON_LABEL` is what the
        renderer was given too, so an option the button says in full is one the
        body left to it and an option the button had to cut is one the body
        kept whole.

        The view is stopped before it is returned. Nothing here waits on
        discord.py's own dispatch — a press arrives as a gateway interaction
        and is resolved against the stored card, which is what makes it survive
        a restart — and an unstopped view is filed in the client's view store
        for the life of the process, one per card ever posted.
        """
        if isinstance(content, TurnActivity):
            return self._activity_control(content, stopping) if controls else None
        if not isinstance(content, RequestCard) or not drawn.answerable:
            return None
        if not offered and not picks:
            return None
        view = discord.ui.View(timeout=None)
        if picks:
            menu_id = _picks_id(content.reference.token)
            if len(menu_id) > _MAX_CUSTOM_ID:
                raise RichContentFailed(
                    f"Cannot put a menu on request {content.request.request_id} "
                    f"in Discord: its answer would carry {len(menu_id)} "
                    f"characters and Discord allows {_MAX_CUSTOM_ID}.",
                    text=self.rich_fallback_text(content),
                )
            view.add_item(
                discord.ui.Select(
                    custom_id=menu_id,
                    placeholder=_MENU_PLACEHOLDER,
                    min_values=1,
                    max_values=len(picks),
                    options=[
                        discord.SelectOption(
                            label=_menu_label(control), value=str(control.position)
                        )
                        for control in picks
                    ],
                )
            )
        for control in offered:
            custom_id = option_press_id(content.reference.token, control.position)
            if len(custom_id) > _MAX_CUSTOM_ID:
                raise RichContentFailed(
                    f"Cannot put a button on request {content.request.request_id} "
                    f"in Discord: its press would carry {len(custom_id)} "
                    f"characters and Discord allows {_MAX_CUSTOM_ID}.",
                    text=self.rich_fallback_text(content),
                )
            view.add_item(
                discord.ui.Button(
                    label=numbered_label(control, _MAX_BUTTON_LABEL),
                    custom_id=custom_id,
                    style=discord.ButtonStyle.secondary,
                )
            )
        view.stop()
        return view

    def _activity_control(
        self, content: TurnActivity, stopping: str | None
    ) -> discord.ui.View | None:
        """What a status message offers: the way into its tool log, and the
        way to end what it is describing.

        Discord's status is one line: what the turn is doing and for how
        long. Slack posts the calls themselves into the channel beside it;
        here they are a press away and private to whoever presses, which is a
        placement decision rather than an access one — the same list, read by
        one person instead of by a channel.

        The two are offered on their own terms, because they are answered by
        different halves of the bridge and either half can be missing. Reading
        the log needs a publisher that knows which turn a message is showing;
        stopping needs an inbound path a press can be handed to. An adapter
        running without one of them — a demo, a test, a bridge whose sessions
        are not published — would be drawing a button onto a question nobody
        can answer.

        The attention slot gets both. It is one sentence saying somebody has to
        act, drawn from no items of its own, and the first thing a reader of it
        wants is what the session was doing when it went wrong — so it is the
        message that needs the log most, not the one to keep it off. Stop is
        there for the reason it is anywhere: a session that needs attention is
        often a session somebody wants to stop, and the control's presence is
        settled across platforms by whether there is a turn to end rather than
        by what each one puts beside it.

        Every redraw builds this again, so the buttons come off at the moment
        they stop being pressable and the stop control re-points itself when a
        queued turn becomes the running one, without anything having to
        remember what the message last carried.
        """
        view = discord.ui.View(timeout=None)
        if self._resolve_activity is not None:
            view.add_item(
                discord.ui.Button(
                    label=_ACTIVITY_LABEL,
                    custom_id=_ACTIVITY_VIEW_ID,
                    style=discord.ButtonStyle.secondary,
                )
            )
        if stopping is not None:
            view.add_item(
                discord.ui.Button(
                    label=INTERRUPT_LABEL,
                    custom_id=_interrupt_id(stopping),
                    style=discord.ButtonStyle.danger,
                )
            )
        view.stop()
        return view if view.children else None

    def _mention(self, external_user_id: str | None) -> str | None:
        """`<@id>` for a Discord user id, or None where there is nothing to name.

        No lookup, unlike the platforms whose mention syntax needs a handle:
        Discord resolves the id itself at render time, so this costs no call
        and cannot fail for a user this process has never seen.
        """
        if not external_user_id:
            return None
        try:
            return f"<@{int(external_user_id)}>"
        except ValueError:
            logger.warning(
                "Cannot mention %r on Discord: it is not a user id.",
                external_user_id[:64],
            )
            return None

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        """Post a turn's status or a request's card, as the agent itself.

        Raises on every failure, unlike `send_message`, which reports one by
        returning `None`: a publication that silently did not happen is a
        reservation nothing retries and a turn the channel never sees. What it
        raises is the point — `RichContentFailed` is the caller's licence to
        discard the reservation and try again, so it is reserved for a refusal
        Discord actually gave. A send whose outcome nobody knows raises the
        transport's own error and keeps the reservation.

        A `thread_root_id` is where the content belongs, and this never
        substitutes the parent channel for it. Where no thread exists and none
        can be made, `ThreadUnavailable` says so and the caller decides: the
        channel root is the same audience as a turn addressed to the channel
        root, and a different one from a thread that has been deleted, and
        nothing Discord can be asked distinguishes the two.

        Where a thread exists and Discord will not let us into it, that is
        refused outright. The thread may be private, and a request carries the
        agent's question and its options — posting it to the parent would hand
        the contents of a conversation to people who were not in it. A question
        nobody can see is bad; a question the wrong people can see is worse,
        and unlike the first it cannot be undone.

        Pass `thread_root_id=None` to post at the channel root deliberately.
        """
        fallback = self.rich_fallback_text(content)
        try:
            target = await self._get_channel(int(channel_id))
        except Exception as error:
            raise self._rich_failure(
                error,
                f"Discord could not resolve channel {channel_id}",
                fallback,
            ) from error

        lobby = self._channel_type_of(target) == "lobby"
        prefix = f"**{await self.agent_label_for_body(agent_name)}**: " if lobby else ""
        if lobby:
            # A DM card is the bot's own message, and a bot may always put
            # components on one — there is no webhook here to own or not own.
            text, view = self._render_rich(content, prefix=prefix, controls=True)
            kwargs: dict[str, Any] = {} if view is None else {"view": view}
            try:
                sent = await target.send(
                    text,
                    suppress_embeds=True,
                    allowed_mentions=self._mentions_allowed(text, everyone=False),
                    silent=_quiet(content),
                    **kwargs,
                )
            except Exception as error:
                raise self._rich_failure(
                    error, f"Discord refused the post in DM {channel_id}", fallback
                ) from error
            return f"{sent.channel.id}:{sent.id}"

        try:
            webhook = await self._publication_webhook(int(channel_id))
        except Exception as error:
            raise self._rich_failure(
                error,
                f"Discord could not resolve the publication webhook for channel "
                f"{channel_id}",
                fallback,
            ) from error
        text, view = self._render_rich(
            content, prefix=prefix, controls=self._offers_buttons(int(channel_id))
        )

        thread: Any = None
        if thread_root_id:
            thread = await self._publication_thread(
                int(channel_id), thread_root_id, fallback
            )

        try:
            agent = await self.agent_rendering(agent_name)
            payload: dict[str, Any] = {
                "content": text,
                "avatar_url": agent.icon_url,
                "suppress_embeds": True,
                "allowed_mentions": self._mentions_allowed(text, everyone=False),
                "wait": True,
                "silent": _quiet(content),
            }
            if thread is not None:
                payload["thread"] = thread
            if view is not None:
                payload["view"] = view
            sent = await _WebhookIdentity(agent.field_label, agent_name).send(
                webhook, payload
            )
        except Exception as error:
            raise self._rich_failure(
                error, f"Discord refused the post in channel {channel_id}", fallback
            ) from error
        return f"{sent.channel.id}:{sent.id}"

    async def _publication_thread(
        self, channel_id: int, thread_root_id: str, fallback: str
    ) -> Any:
        """The thread this publication goes in. Never the channel instead.

        `ThreadUnavailable` when no thread exists under the root message and
        one could not be made, which reads the same from here whether the
        thread was never created or was created privately and deleted. Only the
        caller can tell those apart, from where the command was addressed, and
        only the caller may decide that the parent channel will do.

        Every other failure raises as itself. A thread that exists and will not
        open may be private, and the difference between "in a thread" and "in
        the channel" is then the difference between a conversation and an
        audience.
        """
        existing = await self._reachable_thread(channel_id, thread_root_id, fallback)
        if existing is not None:
            return existing
        try:
            return await self._ensure_thread(channel_id, thread_root_id)
        except Exception as error:
            # The create may have been refused because the thread is already
            # there — the one failure that means the opposite of what it looks
            # like. Ask again before reporting that there is none.
            settled = await self._reachable_thread(channel_id, thread_root_id, fallback)
            if settled is not None:
                return settled
            raise ThreadUnavailable(
                f"Discord has no thread under {thread_root_id} in channel "
                f"{channel_id} and would not make one: {error}",
                text=fallback,
            ) from error

    async def _reachable_thread(
        self, channel_id: int, thread_root_id: str, fallback: str
    ) -> Any:
        """The thread already hanging from this message, if there is one.

        `None` means Discord said there is none: a message with no thread under
        it answers a channel fetch with "unknown channel", because a Discord
        thread is a channel whose id is the message's own. Anything else it
        says is not that answer, and is refused rather than read as absence —
        "there is no thread here" and "this thread is not yours" must not be
        confused, because the first invites posting in the channel instead and
        the second is how a private conversation becomes a public one.

        Refusing is safe for the caller's reservation in a way a failed send is
        not: nothing has been posted at this point, so there is no message
        anywhere that a retry could duplicate.
        """
        thread_id = self._thread_channel_id(thread_root_id)
        if thread_id is None:
            return None
        client = self._require_client()
        cached = client.get_channel(thread_id)
        if cached is not None:
            return cached
        try:
            return await client.fetch_channel(thread_id)
        except discord.NotFound:
            return None
        except Exception as error:
            raise RichContentFailed(
                f"Discord will not say what is under {thread_root_id} in channel "
                f"{channel_id}, so this publication has nowhere it is known to "
                f"belong. The channel is not a substitute: a thread this bridge "
                f"cannot open may be one the channel cannot read either. {error}",
                text=fallback,
            ) from error

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        """Redraw a publication in place, including the last time.

        A status is never taken down. A turn that has ended is edited to its
        final state and stays where it was published — in a thread, at the
        channel root or in a DM alike — as the record that the turn ran, how
        long it took and where to open it. Deleting it at the channel root left
        a reader scrolling back with none of that. A settled request card is
        edited too, down to the one line `request_record` draws, with its
        buttons taken off.

        Not `update_message`, which logs and returns. That is right for a
        status line nobody is waiting on and wrong here: a card that failed to
        redraw is still showing a settled request as open, and the caller has a
        reply to post about that — but only if it is told.

        `agent_name` is what a DM redraw writes back into the body. A webhook
        message keeps its sender through an edit because Discord keeps it; a DM
        has no webhook, so the name is part of the message and an edit that
        forgot it would publish the turn as the bot.
        """
        _, message_id = self._parse_message_ref(message_ref)
        if not message_id:
            raise RichContentFailed(
                f"Cannot redraw Discord publication {message_ref!r}: it is not a "
                "location:message reference.",
                text=self.rich_fallback_text(content),
            )
        try:
            target = await self._get_channel(int(channel_id))
        except Exception as error:
            raise self._rich_failure(
                error,
                f"Discord could not resolve channel {channel_id}",
                self.rich_fallback_text(content),
            ) from error

        lobby = self._channel_type_of(target) == "lobby"
        prefix = f"**{await self.agent_label_for_body(agent_name)}**: " if lobby else ""
        if lobby:
            controls = True
        else:
            try:
                await self._publication_webhook(int(channel_id))
            except Exception as error:
                raise self._rich_failure(
                    error,
                    f"Discord could not resolve the publication webhook for "
                    f"channel {channel_id}",
                    self.rich_fallback_text(content),
                ) from error
            controls = self._offers_buttons(int(channel_id))
        # A post notifies; an edit does not. Repeating the mention on every
        # redraw would be a handle in the channel that never reaches anybody
        # it has not already reached.
        text, view = self._render_rich(
            replace(content, notify_external_id=None), prefix=prefix, controls=controls
        )
        await self._edit_rich(
            channel_id,
            message_ref,
            text,
            view,
            lobby=lobby,
            fallback=self.rich_fallback_text(content),
        )

    async def _edit_rich(
        self,
        channel_id: str,
        message_ref: str,
        text: str,
        view: discord.ui.View | None,
        *,
        lobby: bool,
        fallback: str,
    ) -> None:
        """Redraw a publication, including the buttons it does or does not keep.

        `view` is passed on every edit rather than only when there is one,
        because leaving it out leaves the components alone: a settled card
        would keep the buttons it was posted with and go on inviting a press
        that can no longer land. `None` is what takes them off.

        `fallback` is what a refused edit is reported with, in place of `text`:
        the drawing that was going on the message assumes the buttons beside
        it, and a failure notice carries none.
        """
        location_id, message_id = self._parse_message_ref(message_ref)
        try:
            if lobby:
                target = await self._get_channel(int(location_id or channel_id))
                message = await target.fetch_message(int(message_id))
                await message.edit(
                    content=text,
                    view=view,
                    allowed_mentions=self._mentions_allowed(text, everyone=False),
                )
                return
            kwargs: dict[str, Any] = {}
            if location_id and location_id != channel_id:
                kwargs["thread"] = discord.Object(id=int(location_id))
            webhook = await self._publication_webhook(int(channel_id))
            await webhook.edit_message(
                int(message_id),
                content=text,
                view=view,
                allowed_mentions=self._mentions_allowed(text, everyone=False),
                **kwargs,
            )
        except Exception as error:
            raise self._rich_failure(
                error,
                f"Discord refused the edit to {message_ref} in channel {channel_id}",
                fallback,
            ) from error

    def _rich_failure(self, error: Exception, description: str, text: str) -> Exception:
        """The exception to raise for `error`: Discord's refusal, or its own.

        Raising the original back is what keeps an uncertain send's reservation
        alive, so this returns rather than raises — the caller writes
        `raise ... from error` and the chain stays intact either way.
        """
        return _as_rich_failure(error, description=description, text=text) or error

    @staticmethod
    def _removal_failure(error: Exception, description: str) -> Exception:
        """What a failed deletion should be reported as.

        Only a wait survives as itself. Everything else — a refusal, a server
        error, a request that never came back — becomes `RemovalFailed`,
        because the caller does the same thing with all three: keep the settled
        card, record nothing, and ask again later. The uncertainty an
        uncertain *send* has to preserve does not arise here, since asking
        again about a deletion that did land is answered with "already gone".
        """
        classified = _as_rich_failure(error, description=description, text="")
        if isinstance(classified, RichContentThrottled):
            return classified
        return RemovalFailed(f"{description}: {error}")

    async def remove_publication(self, channel_id: str, message_ref: str) -> None:
        """Take an answered card out of the channel, or say why it is still there.

        Only the message being absent is success, and only the routes that
        answer about the message may establish it. Finding the channel, and
        finding the webhook that posted the card, are both steps before the
        deletion; a 404 from either is about the step, not about the card.
        """
        if self._require_connection().client_or_none is None:
            raise RemovalFailed("Discord client not connected.")

        location_id, message_id = self._parse_message_ref(message_ref)
        if not location_id.isdigit() or not message_id.isdigit():
            raise RemovalFailed(
                f"Not a Discord location:message reference: {message_ref}."
            )

        description = f"Discord would not delete {message_ref} in channel {channel_id}"
        try:
            target = await self._get_channel(int(channel_id))
            lobby = self._channel_type_of(target) == "lobby"
        except Exception as error:
            raise self._removal_failure(error, description) from error

        if lobby:
            await self._remove_own_message(
                int(location_id), int(message_id), message_ref, description
            )
            return

        try:
            # The publication webhook, not the agents' one: a webhook may
            # delete only what it sent, and this is what sent the card. A
            # webhook that cannot be resolved is not a card that is gone, so
            # this is outside the deletion's own error handling.
            webhook = await self._publication_webhook(int(channel_id))
        except Exception as error:
            raise self._removal_failure(error, description) from error

        kwargs: dict[str, Any] = {}
        if location_id != channel_id:
            kwargs["thread"] = discord.Object(id=int(location_id))
        try:
            await webhook.delete_message(int(message_id), **kwargs)
        except discord.NotFound as error:
            if error.code != _UNKNOWN_MESSAGE_CODE:
                # "Unknown Webhook", most often: this webhook is not there any
                # more, which is a fact about the webhook and none about the
                # card.
                raise self._removal_failure(error, description) from error
            await self._confirm_card_gone(
                int(location_id), int(message_id), message_ref, error
            )
        except Exception as error:
            raise self._removal_failure(error, description) from error

    async def _remove_own_message(
        self, location_id: int, message_id: int, message_ref: str, description: str
    ) -> None:
        """Delete a DM card, which the bot posted as itself.

        No webhook is involved, so the deletion goes through the channel — the
        route that answers about the message — and a 404 from it is the card's
        absence and nothing else.
        """
        try:
            location = await self._get_channel(location_id)
        except Exception as error:
            raise self._removal_failure(error, description) from error
        try:
            await location.get_partial_message(message_id).delete()
        except discord.NotFound as error:
            self._say_already_gone(message_ref, error)
        except Exception as error:
            raise self._removal_failure(error, description) from error

    async def _confirm_card_gone(
        self, location_id: int, message_id: int, message_ref: str, error: Exception
    ) -> None:
        """Ask the channel whether the card is really gone.

        A webhook answers "Unknown Message" for a message that is not there
        *and* for one it did not send, and it cannot tell them apart. That
        second reading is not hypothetical: the publication webhook is looked
        up by name and created when no match is found, so a webhook deleted in
        the channel's settings is replaced by one that never sent any of the
        cards already posted. Taking its 404 at face value would retire every
        one of them while they stayed on the screen.

        The channel route answers about the message, so it is the one that can
        settle it.

        Classified like any other failed removal, so a channel read that is
        throttled still arrives as a wait. Discord rate-limits per route, and
        this route is reached only after the webhook route has already
        answered: a 429 here is the likeliest one on the whole path, and the
        delay it carries is the only thing that makes the retry useful.
        """
        try:
            location = await self._get_channel(location_id)
            await location.fetch_message(message_id)
        except discord.NotFound:
            self._say_already_gone(message_ref, error)
            return
        except Exception as failure:
            raise self._removal_failure(
                failure,
                f"Discord said the webhook does not know message {message_ref}, "
                f"and reading the channel to find out whether the card is still "
                f"there did not work either",
            ) from failure
        raise RemovalFailed(
            f"Discord card {message_ref} is still in the channel: the "
            f"publication webhook did not send it and so cannot delete it."
        )

    @staticmethod
    def _say_already_gone(message_ref: str, error: Exception) -> None:
        # Nothing at the address, which is what was asked for. Worth a line
        # because the innocent reading — someone deleted the card by hand, or
        # an acknowledgement we never saw was real — is not the only one.
        logger.warning(
            "Discord card %s was already gone when it was taken back: %s",
            message_ref,
            error,
        )

    def listening(self) -> bool:
        """Whether the Gateway's events reach this bridge: its connection is
        open as the socket, not logged in for the API alone
        (`SupportsReadBack`)."""
        connection = self._connection
        client = connection.client_or_none if connection is not None else None
        return client is not None and client.is_ready()

    async def read_back(self, since: datetime, channel_ids: Collection[str]) -> int:
        """Hand on what people said in these channels, and in the threads
        open under them, after `since`, as the gateway would have
        (`SupportsReadBack`): Discord sends nothing again to a bot that was
        not connected. A channel and its threads feed one room, so their
        messages are handed on together in the order they were sent. A
        place with nothing newer than `since` is not read, and how far back
        `since` goes is what bounds the rest.

        What was handed on already is handed on again rather than skipped:
        it may be a live message waiting for this read-back, and a reply
        read back before it would lose its thread. A post or a command
        handed on twice is written once."""
        bot_user_id = self._require_connection().bot_user_id
        handed = 0
        for channel_id in channel_ids:
            said: list[Any] = []
            for place in await self._read_back_places(int(channel_id), since):
                try:
                    async for message in place.history(
                        after=since, limit=None, oldest_first=True
                    ):
                        if message.webhook_id is None and not message.author.bot:
                            said.append(message)
                except discord.HTTPException as e:
                    logger.warning(
                        "Could not read back Discord channel %s: %s", place.id, e
                    )
            for message in sorted(said, key=lambda message: message.id):
                if message.type not in ALLOWED_MESSAGE_TYPES:
                    continue
                self._remember_seen(message.id)
                try:
                    await self._hand_on(message, bot_user_id)
                except Exception:
                    logger.exception(
                        "Could not hand on Discord message %s read back from "
                        "channel %s",
                        message.id,
                        channel_id,
                    )
                    continue
                handed += 1
        return handed

    async def _read_back_places(self, channel_id: int, since: datetime) -> list[Any]:
        """The channel and the threads open under it, those with a message
        after `since`."""
        try:
            channel = await self._get_channel(channel_id)
        except (discord.HTTPException, ChannelNotBindable) as e:
            logger.warning("Could not read back Discord channel %s: %s", channel_id, e)
            return []
        return [
            place
            for place in [channel, *getattr(channel, "threads", [])]
            if _said_after(getattr(place, "last_message_id", None), since)
        ]

    async def find_request_card(
        self,
        channel_id: str,
        thread_root_id: str | None,
        token: str,
        created_at: datetime,
        handle: str | None,
    ) -> str | None:
        """Look for a card this bridge may already have posted.

        Asked when a post's outcome is unknown — the request timed out, or the
        process died between sending and recording the id. The answer decides
        between binding the reservation to what is there and asking the same
        question twice, so a lookup that cannot be trusted comes back as
        `None`: the reservation survives and the question is asked again later.

        Two things have to hold, and neither is enough alone. The message must
        have been posted by the publication webhook, which nothing but a status
        or a card is ever sent through, so an agent's own words can never be
        mistaken for one however closely they read like it — a reply beginning
        "I can explain the request `R7` syntax" arrives on the webhook agents
        speak through, and is not a candidate here at all. And it must carry a
        card's heading line for this handle, which is what picks this card out
        from the other publications beside it.

        The heading is looked for line by line rather than at the top, because
        the top of a card is the mention that notifies whoever asked, and in a
        DM it is the agent's name as well.

        A DM has no webhooks, so there the bot is the author and the heading
        test is carrying the weight on its own. See `_is_publication`.

        `handle` is `None` for a turn's activity, which prints no handle and so
        cannot be found this way. That publication stays unconfirmed rather
        than being posted twice — see the warning below, and D14.
        """
        if handle is None:
            logger.warning(
                "Cannot look for the Discord publication marked %s in channel %s: "
                "a webhook message carries no metadata here, so only a request "
                "card, which prints its own handle, can be recognised again. This "
                "turn's status stays unconfirmed rather than being posted twice.",
                token,
                channel_id,
            )
            return None
        client = self._require_connection().client_or_none
        if client is None:
            logger.warning(
                "Cannot look for card %s in Discord channel %s: not connected.",
                handle,
                channel_id,
            )
            return None

        stamped = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
        after = stamped - _RECOVERY_SKEW
        wanted = f"· request `{self._rich_escape(handle)}`"
        for place in await self._recovery_places(channel_id, thread_root_id):
            author = await self._publication_author(place)
            if author is None:
                continue
            try:
                async for message in place.history(
                    after=after, limit=_RECOVERY_LIMIT, oldest_first=True
                ):
                    if not self._is_publication(message, author):
                        continue
                    if self._heads_a_card(message.content or "", wanted):
                        return f"{message.channel.id}:{message.id}"
            except Exception as e:
                logger.warning(
                    "Could not read Discord channel %s looking for card %s: %s.",
                    place.id,
                    handle,
                    e,
                )
        return None

    @staticmethod
    def _heads_a_card(content: str, wanted: str) -> bool:
        """Whether this text carries a card's heading line for one handle.

        A heading is a whole line, bold from its first character and ending in
        the handle it answers to. Requiring both ends of the line means a
        sentence that happens to quote the handle is not enough, and requiring
        a line rather than the start of the message means the mention above it
        does not hide it.
        """
        return any(
            line.startswith("**") and line.endswith(wanted)
            for line in content.split("\n")
        )

    async def _recovery_places(
        self, channel_id: str, thread_root_id: str | None
    ) -> list[Any]:
        """Where a card posted for this channel and thread could have landed.

        Both, in order, because `post_rich` falls back to the channel root when
        a thread cannot be resolved — so a card whose outcome is unknown may be
        in either. The thread is only looked up, never created: creating one
        here would be answering "where is it?" by making a new empty place it
        certainly is not in.
        """
        places: list[Any] = []
        if thread_root_id:
            thread_id = self._thread_channel_id(thread_root_id)
            if thread_id is not None:
                try:
                    places.append(await self._get_channel(thread_id))
                except Exception as e:
                    logger.warning(
                        "Could not open the Discord thread under %s: %s.",
                        thread_root_id,
                        e,
                    )
        try:
            places.append(await self._get_channel(int(channel_id)))
        except Exception as e:
            logger.warning("Could not open Discord channel %s: %s.", channel_id, e)
        return places

    async def _publication_author(self, place: Any) -> int | None:
        """Who a publication in `place` would have been posted by.

        The publication webhook's id in a guild, the bot's own id in a DM,
        where there are no webhooks to have. `None` means the question cannot
        be answered here, and a search that cannot say who wrote a message has
        no business adopting one — better an unbound reservation than a
        reservation bound to somebody else's sentence.

        Resolved rather than read off the cache. After a restart nothing has
        posted to this channel yet, so the cache is empty and every message in
        it would look like a stranger's.
        """
        parent = getattr(place, "parent", None) or place
        if self._channel_type_of(parent) == "lobby":
            return self._require_connection().bot_user_id or None
        try:
            return (await self._publication_webhook(parent.id)).id
        except Exception as e:
            logger.warning(
                "Could not resolve the Discord publication webhook for channel "
                "%s, so nothing there can be told from anybody else's message: "
                "%s.",
                parent.id,
                e,
            )
            return None

    @staticmethod
    def _is_publication(message: Any, author: int) -> bool:
        """Whether this message came from the sender publications come from.

        A guild message says so exactly: `webhook_id` is set by Discord, not by
        anything that wrote the content, and only publications go through that
        webhook. A DM message can only say that the bot sent it — the bot also
        relays the agent's ordinary replies there, so in a DM this narrows the
        field rather than settling it, and the caller's heading-line test is
        what settles it. Recorded in D18 as the weaker of the two.
        """
        webhook_id = getattr(message, "webhook_id", None)
        if webhook_id is not None:
            return bool(webhook_id == author)
        return bool(getattr(getattr(message, "author", None), "id", None) == author)

    async def is_first_reply(
        self, channel_id: str, root_ref: str, message_ref: str
    ) -> bool:
        """Whether this message is the first thing said inside a thread.

        A Discord thread is a channel whose id is the id of the message it was
        created from, and the root message itself lives in the parent channel —
        so the thread's first message is the first reply, with nothing to skip
        over. Read from Discord each time rather than counted here: two replies
        arriving at once would both look like the first to anything counting
        locally, and each would decide the request.

        Never raises. This is on the inbound path of every message, ahead of
        the relay, so an exception out of it is not a refused answer but a
        message the room never sees.
        """
        thread_id = self._thread_channel_id(root_ref)
        if thread_id is None or self._require_connection().client_or_none is None:
            logger.warning(
                "Cannot read the Discord thread under %s in %s, so %s does not "
                "answer the card there.",
                root_ref,
                channel_id,
                message_ref,
            )
            return False
        try:
            thread = await self._get_channel(thread_id)
            async for message in thread.history(limit=1, oldest_first=True):
                return f"{message.channel.id}:{message.id}" == message_ref
        except Exception as e:
            logger.warning(
                "Could not read the Discord thread under %s in %s: %s. Treating "
                "%s as not the first reply.",
                root_ref,
                channel_id,
                e,
                message_ref,
            )
        return False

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
        """Put a mark on the message being worked on, or take it off.

        One mark between every agent, because every agent posts through one
        bot application here and a reaction belongs to whoever added it. The
        publisher already counts the turns holding it, so the first to want it
        adds it and the last to finish removes it.

        `force` is the durable publisher reconciling after a restart, when this
        process's record of what is already on the message is empty and wrong
        rather than empty and right.

        Raises where another attempt might work, so the publisher retries and
        records the turn as drawn only once the channel shows what it says it
        shows. A missing permission is not that: it would be retried for the
        life of the turn and refused every time, so it is reported once and
        the turn goes on without the mark.
        """
        # Only a `channel:message` pair of ids names a Discord message. A
        # button press is relayed under a reference of its own
        # (`<card>#press:<button>:<sender>`) with no message behind it; raising
        # on one would have the publisher retry it for good.
        location_id, message_id = self._parse_message_ref(message_ref)
        if not (location_id.isdigit() and message_id.isdigit()):
            logger.warning(
                "Cannot mark %s: not a Discord message reference.",
                message_ref,
            )
            return
        if not force and on == ((message_ref, mark) in self._marked):
            return
        await self._react(message_ref, mark=mark, on=on)

    async def notify_working(
        self, channel_id: str, agent_name: str, thread_root_id: str | None
    ) -> None:
        """The one-shot typing nudge, where the agent was asked.

        Discord expires it after about ten seconds, so it costs the channel
        nothing and it is the only signal that arrives before the first post.
        Sent into a thread only if that thread already exists: a typing
        indicator is not worth creating a thread for, and one created here
        would be an empty thread on a message somebody may never get a reply in.
        """
        target: Any = None
        if thread_root_id:
            thread_id = self._thread_channel_id(thread_root_id)
            client = self._require_connection().client_or_none
            if thread_id is not None and client is not None:
                target = client.get_channel(thread_id)
        if target is None:
            try:
                target = await self._get_channel(int(channel_id))
            except Exception as e:
                logger.warning(
                    "Could not open Discord channel %s to signal that %s has "
                    "started: %s.",
                    channel_id,
                    agent_name,
                    e,
                )
                return
        try:
            await target.typing()
        except Exception as e:
            logger.warning(
                "Could not signal in Discord channel %s that %s has started: %s.",
                channel_id,
                agent_name,
                e,
            )

    @staticmethod
    def _thread_channel_id(thread_root_ref: str) -> int | None:
        """The id of the thread rooted at this message ref.

        A Discord thread is a channel whose id equals the id of the message it
        was created from, so the ref's message half is the thread's id —
        whether or not the thread has been created yet.
        """
        try:
            return int(thread_root_ref.split(":", 1)[-1])
        except ValueError:
            return None

    async def _react(self, message_ref: str, *, mark: ActivityMark, on: bool) -> None:
        """Add or remove a mark, letting through whatever another attempt might fix.

        Two endings are final rather than worth retrying: the message is gone,
        or this guild will never allow the reaction. Everything else is left to
        raise, so a caller that can try again knows it should.

        A missing permission is final *here* — the same call would be refused
        the same way — so it is raised as `ActivityMarkRefused` rather than
        swallowed. It is not final for the turn: access to a channel can come
        back, and a mark that could not be *removed* is still on the message
        saying an agent is working on something it finished. That is not an
        absence but a false statement, and whether it is outstanding is a
        question about what was put there, which the publisher's durable record
        answers and this method cannot.
        """
        location_id, message_id = self._parse_message_ref(message_ref)
        client = self._require_client()
        key = (message_ref, mark)
        try:
            channel = await self._get_channel(int(location_id))
            message = channel.get_partial_message(int(message_id))
            if on:
                await message.add_reaction(_REACTION[mark])
                self._marked.add(key)
            else:
                await message.remove_reaction(_REACTION[mark], client.user)
                self._marked.discard(key)
        except discord.NotFound:
            # The message (or the reaction) is gone; the end state is what was
            # wanted either way.
            self._marked.discard(key)
        except discord.Forbidden as error:
            if on:
                raise ActivityMarkRefused(
                    f"Discord refused the {mark} reaction on {message_ref} — the "
                    f"bot is missing the Add Reactions permission here. Turns still "
                    f"show their status message; only the mark on the message being "
                    f"answered is missing. Re-invite the bot with the permissions "
                    f"in DISCORD_SETUP.md."
                ) from error
            raise ActivityMarkRefused(
                f"Discord refused to take the {mark} reaction off {message_ref}. "
                f"Removing our own reaction needs no permission of its own, so this "
                f"is the bot's access to the channel rather than the reaction: check "
                f"it can still see {message_ref}."
            ) from error

    # ── Channels ─────────────────────────────────────────────────────────────

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        if channel_type in ("group", "direct"):
            raise ValueError(
                f"Cannot create {channel_type} channels — they are initiated from the messaging platform"
            )

        channel_name = self.channel_name_for(name)
        if not channel_name:
            # Discord channel names keep only lowercase letters, digits, "-"
            # and "_", so a room named only in other characters (all emoji,
            # or a non-Latin script) leaves nothing to send, and Discord would
            # refuse the empty name with a form error.
            raise ValueError(
                f"Discord can't name a channel after the room name {name!r}: "
                "nothing is left once characters other than lowercase letters, "
                "digits, hyphens and underscores are removed. Give the room a "
                "name with some of those."
            )
        try:
            guild = await self._get_guild()
            channel = await guild.create_text_channel(
                name=channel_name,
                topic=topic,
                overwrites=(
                    self._private_channel_overwrites(guild)
                    if channel_type == "channel_private"
                    else {}
                ),
            )
        except discord.HTTPException as error:
            raise _channel_creation_refused(error, channel_name) from error
        return CreatedChannel(id=str(channel.id), name=channel.name)

    @classmethod
    def channel_name_for(cls, room_name: str) -> str:
        return cls._sanitize_channel_name(room_name)

    async def retire_channel(self, external_channel_id: str) -> RetireOutcome:
        try:
            channel = await self._get_channel(int(external_channel_id))
        except discord.NotFound:
            return RetireOutcome(outcome="deleted")
        except discord.HTTPException as e:
            return RetireOutcome.failed(f"Discord would not find the channel: {e}")
        if getattr(channel, "guild", None) is None:
            return RetireOutcome.failed(
                "This Discord chat is a direct message, which a bot cannot delete"
            )
        try:
            await channel.delete(reason="Its Switch room was deleted")
        except discord.NotFound:
            return RetireOutcome(outcome="deleted")
        except discord.HTTPException as e:
            return RetireOutcome.failed(f"Discord refused to delete the channel: {e}")
        return RetireOutcome(outcome="deleted")

    async def search_directory_users(self, query: str) -> list[DirectoryUser]:
        """Find guild members whose username or nickname starts with `query`.

        Asks Discord to do the matching rather than pulling the member list
        and filtering here, so a large guild costs one request either way.
        Discord matches on a prefix, so this searches by prefix — unlike the
        Slack adapter, which has no server-side search and filters a full
        listing on substrings.

        Discord's bot API never exposes a member's email, so `email` is always
        absent here — which is fine, since claiming an account identifies it
        rather than proving who owns it.
        """
        term = query.strip()
        if not term:
            return []
        if not self._listening:
            results = await self._search_members_by_api(term)
            results.sort(key=lambda u: u.display_name.lower())
            return results

        self._require_connection().take_member_search()
        guild = await self._get_guild()
        try:
            members = await guild.query_members(query=term, limit=100)
        except (discord.HTTPException, discord.ClientException) as e:
            raise RuntimeError(f"Discord member search failed: {e}") from e
        except TimeoutError as e:
            # A gateway query that never comes back would otherwise hang the
            # request; surfacing it as a bridge failure gets the caller a 502.
            raise RuntimeError("Discord member search timed out") from e

        results = [
            DirectoryUser(
                external_user_id=str(member.id),
                # `member.name` is what the inbound path records as the sender,
                # so a claim made from this list matches messages that arrive.
                username=str(member.name),
                display_name=str(getattr(member, "display_name", None) or member.name),
                email=None,
            )
            for member in members
            if not getattr(member, "bot", False)
        ]
        results.sort(key=lambda u: u.display_name.lower())
        return results

    async def _search_members_by_api(self, term: str) -> list[DirectoryUser]:
        """The member search of a quiet copy, which has no Gateway socket to
        query members over: Discord's search endpoint, matching the same
        prefix of a username or nickname. discord.py has no call for it."""
        client = self._require_client()
        try:
            found = await client.http.request(
                Route(
                    "GET",
                    "/guilds/{guild_id}/members/search",
                    guild_id=self._guild_id,
                ),
                params={"query": term, "limit": 100},
            )
        except discord.HTTPException as e:
            raise RuntimeError(f"Discord member search failed: {e}") from e
        results: list[DirectoryUser] = []
        for member in found:
            user = member.get("user") or {}
            if user.get("bot"):
                continue
            username = str(user.get("username", ""))
            results.append(
                DirectoryUser(
                    external_user_id=str(user.get("id", "")),
                    username=username,
                    # Discord's own order for a member's display name.
                    display_name=str(
                        member.get("nick") or user.get("global_name") or username
                    ),
                    email=None,
                )
            )
        return results

    dm_channel_is_private_channel: ClassVar[bool] = True

    async def create_dm_channel(
        self,
        *,
        agent_name: str,
        user_name: str,
        user_external_id: str,
    ) -> str:
        # Discord bots can open real DMs, but DM channels have no webhooks —
        # so no per-agent identity — and DM traffic maps to the deprecated
        # "lobby" flow. Mirror Slack instead: a private channel named after
        # the pair, visible only to the bridge and the user.
        channel_name = self._sanitize_channel_name(f"{agent_name}-{user_name}")
        try:
            guild = await self._get_guild()
        except discord.HTTPException as error:
            raise _channel_creation_refused(error, channel_name) from error
        try:
            member = await self._get_member(guild, user_external_id)
        except discord.HTTPException as error:
            raise _private_chat_member_refused(
                error, channel_name, user_name
            ) from error
        # Its person is let in as the channel is made, so there is no second
        # call to fail and leave a channel only the server's admins can see.
        overwrites = self._private_channel_overwrites(guild)
        overwrites[member] = discord.PermissionOverwrite(view_channel=True)
        try:
            channel = await guild.create_text_channel(
                name=channel_name,
                topic=f"Direct conversation between {user_name} and {agent_name}",
                overwrites=overwrites,
            )
        except discord.HTTPException as error:
            raise _channel_creation_refused(error, channel_name) from error
        return str(channel.id)

    @staticmethod
    def _sanitize_channel_name(name: str) -> str:
        return re.sub(r"[^a-z0-9_-]", "-", name.lower()).strip("-")[:100]

    def _private_channel_overwrites(
        self, guild: Any
    ) -> dict[Any, discord.PermissionOverwrite]:
        """Hidden from everyone but the bot. The bot is named by its id when
        the server isn't cached (fetched over REST, `guild.me` is None):
        leaving it out would lock it out of the channel it makes."""
        overwrites: dict[Any, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False)
        }
        me: Any = getattr(guild, "me", None)
        if me is None:
            client = self._require_client()
            bot_id = client.user.id if client.user is not None else None
            if bot_id is None:
                bot_id = client.application_id
            if bot_id is None:
                raise BridgeOperationError(
                    "Discord didn't say which user the Switch bot is, so a "
                    "private channel would lock the bot out. Try again shortly."
                )
            me = discord.Object(id=bot_id, type=discord.Member)
        overwrites[me] = discord.PermissionOverwrite(view_channel=True)
        return overwrites

    async def channel_deeplink(self, external_channel_id: str) -> str | None:
        """`https://discord.com/channels/<guild>/<channel>` — Discord's
        canonical channel link; the desktop app claims it. Pure: built from
        the configured guild id, no API call needed."""
        if not external_channel_id:
            return None
        return f"https://discord.com/channels/{self._config.guild_id}/{external_channel_id}"

    async def home_deeplink(self) -> str | None:
        """`https://discord.com/channels/<guild>` — the guild's canonical link,
        which the desktop app claims, same as `channel_deeplink`."""
        if not self._config.guild_id:
            return None
        return f"https://discord.com/channels/{self._config.guild_id}"

    async def require_bindable_channel(self, channel_id: str) -> None:
        """Only a channel in this bridge's own guild.

        The shared bot is in every tenant's guild, and even a bot of the
        tenant's own serves one guild per bridge. A guild-less channel is a DM,
        which shared delivery does not carry, so on the shared connection one
        is not this bridge's either.
        """
        target = await self._channel_to_bind(channel_id)
        guild = getattr(target, "guild", None)
        guild_id = getattr(guild, "id", getattr(target, "guild_id", None))
        if guild_id is None and self._config.event_delivery == "shared":
            raise ChannelNotBindable(
                f"Discord channel {channel_id} is a direct message, which this "
                "messaging app does not carry."
            )
        if guild_id is not None and guild_id != self._guild_id:
            raise ChannelNotBindable(
                f"Discord channel {channel_id} is not in this messaging app's server."
            )

    async def _channel_to_bind(self, channel_id: str) -> Any:
        """The channel a room was asked to bind to, with Discord's reason when
        it cannot be read: missing or hidden from the bot is the caller's to
        fix (`ChannelNotUsable`), any other refusal is Discord's
        (`BridgeOperationError`)."""
        try:
            numeric_id = int(channel_id)
        except ValueError as error:
            raise ChannelNotUsable(
                f"{channel_id!r} is not a Discord channel id: those are numbers."
            ) from error
        try:
            return await self._get_channel(numeric_id)
        except discord.NotFound as error:
            raise ChannelNotUsable(
                f"Discord cannot find channel {channel_id}: {error.text or error}"
            ) from error
        except discord.Forbidden as error:
            raise ChannelNotUsable(
                f"Discord will not let the Switch bot see channel {channel_id} "
                f"({error.text or error}). Give it access to the channel, then "
                "try again."
            ) from error
        except discord.HTTPException as error:
            raise BridgeOperationError(
                f"Discord would not describe channel {channel_id} "
                f"({error.status}): {error.text or error}"
            ) from error

    async def check_channel_usable(self, channel_id: str) -> None:
        """The channel exists and the bot can read and post in it.

        In a thread, posting is `send_messages_in_threads`: discord.py's
        `Thread.permissions_for` returns the parent's permissions without
        mapping one onto the other."""
        channel = await self._channel_to_bind(channel_id)
        guild = getattr(channel, "guild", None)
        if guild is None:
            # A DM or group DM: the bot is in it by definition.
            return
        me = getattr(guild, "me", None)
        if me is None:
            # The bot's own member is not in the guild cache, so its
            # permissions cannot be read. Say so rather than pass unchecked.
            raise BridgeOperationError(
                f"Discord has not told the Switch bot its own permissions in "
                f"the server of channel {channel_id}, so it cannot check that "
                "it may post there. Try again in a moment."
            )
        permissions = channel.permissions_for(me)
        is_thread = getattr(channel, "parent_id", None) is not None
        may_post = (
            permissions.send_messages_in_threads
            if is_thread
            else permissions.send_messages
        )
        if not permissions.view_channel or not may_post:
            raise ChannelNotUsable(
                f"The Switch bot cannot read and post in Discord channel "
                f"{channel_id}. Give it access to the channel, then try again."
            )

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        target = await self._get_channel(int(channel_id))
        return self._channel_type_of(target)

    def _channel_type_of(self, channel: Any) -> ChannelType:
        """Map a Discord channel object to the bridge's ChannelType.

        DMs/group DMs have no guild → lobby (parity with Slack's im/mpim).
        A guild channel is private when @everyone's view_channel is denied
        via permission overwrites. Threads defer to their parent channel.
        """
        guild = getattr(channel, "guild", None)
        if guild is None:
            return "lobby"
        if getattr(channel, "parent_id", None) is not None:
            parent = getattr(channel, "parent", None)
            if parent is None:
                return "channel_public"
            return self._channel_type_of(parent)
        default_role = getattr(guild, "default_role", None)
        if default_role is None:
            return "channel_public"
        overwrite = channel.overwrites_for(default_role)
        if overwrite.view_channel is False:
            return "channel_private"
        return "channel_public"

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
        channel = await self._get_channel(int(channel_id))
        if self._channel_type_of(channel) != "channel_private":
            # Public guild channels are visible to every member — there is no
            # per-channel membership to grant.
            return []
        guild = channel.guild
        failed: list[str] = []
        for user_name, user_id in zip(user_names, user_external_ids):
            try:
                member = await self._get_member(guild, user_id)
                await channel.set_permissions(member, view_channel=True)
            except (discord.HTTPException, ValueError) as e:
                logger.error(
                    "Failed to grant Discord user %s (%s) access to channel %s: %s",
                    user_name,
                    user_id,
                    channel_id,
                    e,
                )
                failed.append(user_id)
        return failed

    # ── Agent identity ───────────────────────────────────────────────────────

    async def create_agent_identity(self, agent: AgentIdentity) -> None:
        """Give the agent a mentionable guild role so its name completes on `@`.

        Discord only autocompletes things it knows about, and an agent is not a
        Discord member — one bot serves all of them, differentiated per message
        by the webhook override. A role is the one handle a bot can mint that
        still appears in the composer's `@` menu, so each agent gets one. The
        role is left empty and carries no permissions: it exists to be
        completable and to arrive as a structured mention, and mentioning it
        notifies nobody.
        """
        self._agent_labels[agent.name] = agent.display_name or agent.name
        if not self._agent_roles_available():
            return
        if agent.name.casefold() in self._agent_role_ids:
            return

        guild = await self._get_guild()
        await self._provision_agent_role(guild, agent)

    async def sync_agent_identities(
        self, agents: Sequence[AgentIdentity]
    ) -> list[tuple[str, BaseException]]:
        """Fetch the guild once and provision every missing agent role against it."""
        for agent in agents:
            self._agent_labels[agent.name] = agent.display_name or agent.name
        if not self._agent_roles_available():
            return []
        pending = [
            agent
            for agent in agents
            if agent.name.casefold() not in self._agent_role_ids
        ]
        if not pending:
            return []
        try:
            guild = await self._get_guild()
        except Exception as exc:
            return [(agent.name, exc) for agent in pending]
        failures: list[tuple[str, BaseException]] = []
        for agent in pending:
            if not self._agent_roles_available():
                break
            try:
                await self._provision_agent_role(guild, agent)
            except Exception as exc:
                failures.append((agent.name, exc))
        return failures

    async def _provision_agent_role(self, guild: Any, agent: AgentIdentity) -> None:
        if not self._agent_roles_available():
            return
        agent_name = agent.name
        if agent_name.casefold() in self._agent_role_ids:
            return
        if not self._listening:
            # The process listening for the bridge makes the role. Two making
            # it at once would make two, so this copy only learns it, for
            # rendering the agent's mentions.
            existing = discord.utils.get(guild.roles, name=agent_name)
            if existing is not None:
                self._agent_role_ids[agent_name.casefold()] = existing.id
            return
        # A role whose name is exactly the agent's is taken to be that agent's,
        # so a role made by hand — the only way to use this where the bot may
        # not manage roles — is adopted rather than duplicated. The match has to
        # be exact: a server's own role must never be captured by an agent that
        # happens to be named similarly.
        existing = discord.utils.get(guild.roles, name=agent_name)
        if existing is not None:
            self._agent_role_ids[agent_name.casefold()] = existing.id
            logger.info(
                "Adopted existing Discord role %s for agent %s", existing.id, agent_name
            )
            return

        try:
            role = await guild.create_role(
                name=agent_name,
                mentionable=True,
                hoist=False,
                permissions=discord.Permissions.none(),
                reason="Switch agent name autocomplete",
            )
        except discord.Forbidden:
            self._disable_agent_roles(
                "the bot is missing the Manage Roles permission — re-invite it "
                "with the permissions in DISCORD_SETUP.md."
            )
            return
        except discord.HTTPException as e:
            if e.code != _MAX_GUILD_ROLES_CODE:
                raise
            self._disable_agent_roles(
                "this server has reached Discord's hard limit of 250 roles — "
                "free some, or turn agent name autocomplete off for this bridge."
            )
            return

        self._agent_role_ids[agent_name.casefold()] = role.id
        logger.info("Created Discord role %s for agent %s", role.id, agent_name)

    async def rename_agent_identity(self, old_name: str, agent: AgentIdentity) -> None:
        """Rename the agent's role in place, so mentions of it keep working.

        Falls back to provisioning a fresh role when the old one cannot be
        found, as on a server where the agent never had one."""
        self._agent_labels.pop(old_name, None)
        self._agent_labels[agent.name] = agent.display_name or agent.name
        if not self._agent_roles_available():
            return
        if not self._listening:
            # The process listening for the bridge renames the role; this copy
            # only learns it under the new name.
            self._agent_role_ids.pop(old_name.casefold(), None)
            await self.create_agent_identity(agent)
            return
        guild = await self._get_guild()
        role_id = self._agent_role_ids.get(old_name.casefold())
        role = (
            guild.get_role(role_id)
            if role_id is not None
            else discord.utils.get(guild.roles, name=old_name)
        )
        if role is None:
            await self.create_agent_identity(agent)
            return
        await role.edit(name=agent.name, reason="Switch agent renamed")
        self._agent_role_ids.pop(old_name.casefold(), None)
        self._agent_role_ids[agent.name.casefold()] = role.id
        logger.info(
            "Renamed Discord role %s from %s to %s", role.id, old_name, agent.name
        )

    async def remove_agent_identity(self, agent: AgentIdentity) -> None:
        """Delete the agent's role, unless people are wearing it.

        A Discord role carries no metadata, so an agent's role is recognised by
        its name alone. That is fine for mentioning — the worst case is a stale
        pill — but not for deleting: a role that happens to share an agent's
        name may be somebody's real role. One with members is therefore left
        alone and said so, since an agent's own role never has any.
        """
        self._agent_labels.pop(agent.name, None)
        if not self._agent_roles_available():
            return
        agent_name = agent.name
        if not self._listening:
            # Deleted by the process listening for the bridge, which alone can
            # see who holds the role: this copy has no member list to check.
            self._agent_role_ids.pop(agent_name.casefold(), None)
            return

        guild = await self._get_guild()
        role_id = self._agent_role_ids.pop(agent_name.casefold(), None)
        role = (
            guild.get_role(role_id)
            if role_id is not None
            else discord.utils.get(guild.roles, name=agent_name)
        )
        if role is None:
            return
        if role.members:
            logger.warning(
                "Left the Discord role %s in place: agent %s is gone but %d "
                "member(s) hold that role, so it is not ours to delete.",
                role.id,
                agent_name,
                len(role.members),
            )
            return

        try:
            await role.delete(reason="Switch agent removed")
        except discord.Forbidden:
            self._disable_agent_roles(
                "the bot is missing the Manage Roles permission — re-invite it "
                "with the permissions in DISCORD_SETUP.md."
            )
            return
        logger.info("Deleted Discord role %s for agent %s", role.id, agent_name)

    async def update_agent_identity(self, agent: AgentIdentity) -> None:
        """The role keeps the agent's name, which is what it is found by;
        only what an argument naming the agent suggests changes."""
        self._agent_labels[agent.name] = agent.display_name or agent.name

    async def suggest_agents(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """The workspace's agents to suggest for an argument that names one,
        matching what has been typed so far (`agent_choices`)."""
        return agent_choices(self._agent_labels, current)

    # ── Agent roles ──────────────────────────────────────────────────────────

    def _agent_roles_available(self) -> bool:
        return self._config.agent_roles and not self._agent_roles_off_reason

    def _disable_agent_roles(self, reason: str) -> None:
        """Stop attempting agent roles on this bridge, saying why, once.

        The setting is on by default, so a server that simply cannot host them
        is an ordinary situation rather than a misconfiguration — but it must
        not be a silent one, and it must not repeat the complaint for every
        agent on every startup.
        """
        if self._agent_roles_off_reason:
            return
        self._agent_roles_off_reason = reason
        logger.warning(
            "Discord agent roles are unavailable on this server: %s Agent names "
            "will not autocomplete in the Discord composer; agents remain "
            "addressable by typing their name.",
            reason,
        )

    def _guild_from_cache(self) -> Any:
        client = self._require_connection().client_or_none
        return client.get_guild(self._guild_id) if client else None

    def _role_name(self, role_id: int) -> str | None:
        guild = self._guild_from_cache()
        role = guild.get_role(role_id) if guild else None
        return getattr(role, "name", None)

    def _member_name(self, user_id: int) -> str | None:
        guild = self._guild_from_cache()
        member = guild.get_member(user_id) if guild else None
        return getattr(member, "name", None)

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        return []

    # ── Translation ──────────────────────────────────────────────────────────

    def _render_outbound(self, content: str) -> str:
        """Switch Markdown for Discord, whose only live mentions are the ones
        this wrote.

        Discord renders markdown natively (bold, code, headers, masked links),
        so only mentions need work. A mention already in `content` came from
        text Switch did not write — a page an agent quoted, a message pasted
        into the room — so it is broken first, with a zero-width space after
        its `<`, and shows as written. Then each `@name` becomes a real
        Discord mention: a resolved user, or an agent that has a role of its
        own so it reads as the same pill a person would have picked from the
        `@` menu. Unknown names stay plain text. Every live mention in the
        result is therefore one this resolved, which is what
        `_mentions_allowed` lets notify.

        The app's own mention is put back, as Slack's is: it is how a notice
        from the bridge core names the app (`render_app_mention`), and it
        notifies nobody."""

        def _replace(match: re.Match[str]) -> str:
            user_id = self._username_to_id.get(match.group(1))
            if user_id:
                return f"<@{user_id}>"
            role_id = self._agent_role_ids.get(match.group(1).casefold())
            return f"<@&{role_id}>" if role_id else match.group(0)

        defused = _MENTION_OPENING.sub("<" + _ZERO_WIDTH_SPACE, content)
        own = self._connection.bot_user_id if self._connection is not None else 0
        if own:
            defused = defused.replace(f"<{_ZERO_WIDTH_SPACE}@{own}>", f"<@{own}>")
        return sub_outside_inline_code(r"@([a-z0-9][a-z0-9._-]*)", _replace, defused)

    def _mentions_allowed(
        self, text: str, *, everyone: bool
    ) -> discord.AllowedMentions:
        """Who `text` may notify: the people and agent roles this adapter
        wrote a mention of for this message, and nobody else.

        Discord pings every `<@id>` and `<@&id>` in a message's raw content
        unless the request lists the ones that may. Text Switch did not write
        — an agent echoing a web page, or a message pasted into the room — can
        carry one naming anybody, a role as wide as the whole server included,
        and an id the bridge has seen before is no safer than one it has not.
        So no such mention reaches here live: `_render_outbound` breaks every
        mention in the text it is given before it turns `@name`s into
        mentions, and `escape_label_for_body` breaks any in a name. What is
        left are the mentions this adapter wrote for this message — an
        `@name` it resolved, or the person a card is for (`_mention`) — and
        those are exactly the ones listed.

        `everyone` is for a message the server marked as room-wide
        (`render_room_wide_mention`), which needs `@everyone` permitted on the
        request as well as written in the text. Nothing else sets it.
        """
        users = sorted({int(found) for found in _USER_MENTION.findall(text)})
        roles = sorted({int(found) for found in _ROLE_MENTION.findall(text)})
        return discord.AllowedMentions(
            everyone=everyone,
            users=[
                discord.Object(id=user) for user in users[:_ALLOWED_MENTION_IDS_MAX]
            ],
            roles=[
                discord.Object(id=role) for role in roles[:_ALLOWED_MENTION_IDS_MAX]
            ],
        )

    def defuse_mass_mentions(self, text: str) -> str:
        """Defuse the words as prose: `allowed_mentions` is Discord's guard.

        Every send refuses `@everyone` and `@here` on the request unless the
        server marked the message, so the words are defused only for how they
        read, leaving code and links exact."""
        return defuse_mass_mention_words_in_prose(text, keep=CODE_AND_URLS)

    def escape_label_for_body(self, label: str) -> str:
        """Defuse Discord's markdown, mentions and `<…>` entity syntax.

        Three things a name can otherwise do to the body it is inlined into:

        - Markdown. `Bo*b` eats the bolding of the prefix it sits in, so
          discord.py's `escape_markdown` backslashes its emphasis characters.
          `ignore_links=False` because a label is a name, not prose: there is
          no URL in it worth keeping legible, and the exemption is a hole.
        - Mass and user mentions. `escape_mentions` breaks `@everyone`,
          `@here` and `<@id>` with a zero-width space after the `@`. It does
          nothing for a plain `@opsbot`, which needs no Discord syntax at all:
          `translate_outbound` resolves any handle it holds an id for into a
          real `<@id>` or `<@&role>`, and `_rich_escape` runs it over escaped
          host text. The base class's `@` rule is what closes that, which is
          why this builds on it rather than replacing it.
        - Everything else Discord resolves from `<…>` — a channel link
          (`<#id>`), a custom emoji (`<:name:id>`), a timestamp (`<t:ts:F>`),
          a slash-command link (`</cmd:id>`). `escape_mentions` covers none of
          these ("this does not include channel mentions") and backslash does
          not escape `<` on Discord, so the syntax is broken instead: a
          zero-width space goes after every `<`. Each of those forms needs its
          sigil immediately after the `<`, so this defuses all of them and
          leaves an ordinary name alone.

        Not covered: a bare URL in a display name still auto-links. Discord
        linkifies one straight out of the raw content and offers no escape for
        it, so a name that is a URL renders as a clickable link. Cosmetic
        rather than a forgery — the link goes where the name says it does."""
        return discord.utils.escape_markdown(
            discord.utils.escape_mentions(super().escape_label_for_body(label)),
            ignore_links=False,
        )

    def translate_inbound(self, raw_message: str) -> str:
        def _replace_user(match: re.Match[str]) -> str:
            # The cache only knows people who have posted. Someone picked from
            # the `@` menu may not have, so fall back to the guild.
            user_id = int(match.group(1))
            name = self._user_names.get(user_id) or self._member_name(user_id)
            return f"@{name}" if name else match.group(0)

        def _replace_role(match: re.Match[str]) -> str:
            # An agent's role is how its name reaches the composer's `@` menu,
            # so picking it there sends `<@&123>` rather than the typed name.
            # Resolving it back to the role's name is what lets the rest of
            # Switch treat it as an ordinary mention — the addressing layer
            # matches on the name and knows nothing about Discord. A role that
            # is not an agent's still reads better as its name than as markup.
            name = self._role_name(int(match.group(1)))
            return f"@{name}" if name else match.group(0)

        def _replace_channel(match: re.Match[str]) -> str:
            client = self._require_connection().client_or_none
            channel = client.get_channel(int(match.group(1))) if client else None
            name = getattr(channel, "name", None)
            return f"#{name}" if name else match.group(0)

        message = re.sub(r"<@&(\d+)>", _replace_role, raw_message)
        message = re.sub(r"<@!?(\d+)>", _replace_user, message)
        return re.sub(r"<#(\d+)>", _replace_channel, message)

    # ── Gateway event handling ───────────────────────────────────────────────

    async def _handle_message(self, message: Any) -> None:
        # The connection routes each message here by guild id (or as a DM), so
        # this handler only ever sees its own guild's messages and DMs — the
        # guild filter that used to live here now lives in DiscordConnection.
        author = message.author
        bot_user_id = self._require_connection().bot_user_id
        # Drop only our own posts (loop prevention): the bot itself and the
        # bridge's webhooks. Third-party bots/webhooks are still bridged.
        if author.id == bot_user_id:
            return
        webhook_id = getattr(message, "webhook_id", None)
        if webhook_id and webhook_id in self._webhook_ids:
            return
        if message.type not in ALLOWED_MESSAGE_TYPES:
            return
        if message.id in self._seen_ids:
            return
        self._remember_seen(message.id)
        await self._hand_on(message, bot_user_id)

    def _remember_seen(self, message_id: int) -> None:
        self._seen_ids[message_id] = None
        if len(self._seen_ids) > self._seen_ids_max:
            self._seen_ids.popitem(last=False)

    async def _hand_on(self, message: Any, bot_user_id: int) -> None:
        """Hand a message on to the bridge, as a command or as a message."""
        author = message.author
        channel = message.channel
        # A message inside a thread is bridged into the PARENT channel's room,
        # threaded under the thread's root message (thread id == root message
        # id on Discord).
        parent_id = getattr(channel, "parent_id", None)
        root_id: str | None = None
        if parent_id is not None:
            channel_id = str(parent_id)
            root_id = f"{parent_id}:{channel.id}"
            channel_name = getattr(getattr(channel, "parent", None), "name", None)
        else:
            channel_id = str(channel.id)
            channel_name = getattr(channel, "name", None)

        username = str(author.name)
        self._user_names[author.id] = username
        self._username_to_id[username] = author.id

        content = str(message.content or "")
        channel_type = self._channel_type_of(channel)
        message_ref = f"{channel.id}:{message.id}"

        typed = _TYPED_COMMAND.fullmatch(content.strip())
        if typed is not None and self._on_command:
            # An ordinary message is translated downstream, but a command
            # branches off before that — and its arguments are exactly where a
            # mention picked from the `@` menu lands, as `<@&123>` markup the
            # dispatcher cannot match a name against.
            raw_args = (typed.group(2) or "").strip()
            args = self.translate_inbound(raw_args) if raw_args else ""
            await self._on_command(
                InboundCommand(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=str(author.id),
                    sender_name=username,
                    command=typed.group(1),
                    args=args,
                    message_ref=message_ref,
                    root_id=root_id,
                    channel_name=channel_name,
                )
            )
            return

        if self._on_message is None:
            return

        pending_files = self._pending_files(getattr(message, "attachments", []) or [])
        self_mention = (
            bool(bot_user_id) and re.search(rf"<@!?{bot_user_id}>", content) is not None
        )
        await self._on_message(
            InboundMessage(
                channel_id=channel_id,
                channel_type=channel_type,
                sender_id=str(author.id),
                sender_name=username,
                content=content,
                message_ref=message_ref,
                root_id=root_id,
                channel_name=channel_name,
                pending_files=pending_files,
                self_mention_token=str(bot_user_id) if self_mention else None,
                # Another bot, or a webhook that is not one of ours (ours were
                # dropped above): an integration posting, not a person.
                sender_is_app=bool(getattr(author, "bot", False))
                or getattr(message, "webhook_id", None) is not None,
            )
        )

    # ── Card presses ─────────────────────────────────────────────────────────

    async def _handle_interaction(self, interaction: discord.Interaction) -> None:
        """Someone pressed a button on a card or a status this bridge posted.

        Who pressed comes from the interaction's own `user`, which Discord
        fills in and the payload cannot: the id in the button says which
        request and which option, or which turn to stop, never who. So a press
        replayed from someone else's client is still attributed to whoever
        actually sent it, and the identity check downstream is against a real
        account rather than a claim.

        Which card, and which session a stop reaches, come from the message the
        press arrived on, addressed the same way `post_rich` addressed it when
        it wrote the reference down — thread or channel, then message. That is
        what makes a press work after a restart: nothing is remembered between
        the two, and the button is read against the stored card or the journal
        entry behind the message rather than against a view still in memory.

        The press is acknowledged before any Switch work, because Discord
        allows three seconds and the authority check is not bounded by them.
        The acknowledgement changes nothing on the screen: the card's own
        redraw is what says an answer was taken, and claiming it here would be
        claiming it before the redraw that proves it. A refusal reaches the
        presser through `tell_actor`, which leaves it in `_PRESS_NOTICE` for
        the follow-up below — private to them, so a channel does not watch
        somebody be told no.

        Nothing here dedupes. The same press twice is the same option against
        the same revision, or the same turn named by the same message — which
        the shared layer derives one command id from either way, so the second
        press is the first rather than a second answer.
        """
        if interaction.type is discord.InteractionType.modal_submit:
            if interaction.guild_id == self._guild_id:
                await self._handle_secret_submission(interaction)
            return
        if interaction.type is not discord.InteractionType.component:
            return
        if interaction.guild_id is not None and interaction.guild_id != self._guild_id:
            return
        data: dict[str, Any] = dict(interaction.data or {})
        custom_id = str(data.get("custom_id") or "")
        # A link prompt is a direct message, which carries no server, so its
        # buttons say whose it is. Another bridge on the same bot sent it.
        if prompt_guild(custom_id) not in (None, self._guild_id):
            return
        if custom_id.split(":", 1)[0] == _ACTIVITY_PREFIX:
            await self._handle_activity(interaction, custom_id)
            return
        dispatch = _press_action(custom_id)
        if dispatch is None:
            return
        channel = interaction.channel
        message = interaction.message
        if channel is None or message is None:
            logger.warning(
                "A press on a Switch card carried no message to answer against, "
                "so there is nothing to resolve it to."
            )
            return
        if self._on_interaction is None:
            logger.warning(
                "A press on a Switch message in Discord channel %s has nowhere "
                "to go: this bridge handles no interactions, so the message "
                "should not have been drawn with buttons.",
                channel.id,
            )
            return

        action_id, value = dispatch
        # A modal can only be a press's first response, so Answer is answered
        # by `open_secret_form` or the reply in `_tell_presser` instead.
        if action_id != ANSWER_ACTION and not await self._acknowledge(
            interaction,
            f"a press of {custom_id.split(':', 1)[0]!r} on message {message.id} "
            f"in channel {channel.id}",
        ):
            return

        user = interaction.user
        name = str(user.name)
        # A press is a sighting of that account in this channel, and the same
        # thing a message teaches: the name a mention needs, and the id a
        # handle resolves to.
        self._user_names[user.id] = name
        self._username_to_id[name] = user.id

        # A card in a thread belongs to the parent channel's room, exactly as
        # a message in that thread does — and that is the channel the card was
        # recorded against.
        parent_id = getattr(channel, "parent_id", None)
        channel_id = str(parent_id if parent_id is not None else channel.id)

        message_ref = f"{channel.id}:{message.id}"
        card_ref = message_ref if action_id.startswith(UI_ACTION_PREFIX) else None
        if card_ref is not None:
            # shortcut: two presses on one card at once share this slot, so one
            # may leave its buttons pressable; key by press if that matters.
            self._pressed_cards[card_ref] = interaction
        notices: list[str] = []
        held = _PRESS_NOTICE.set(notices)
        try:
            await self._on_interaction(
                InboundInteraction(
                    channel_id=channel_id,
                    sender_id=str(user.id),
                    sender_name=name,
                    sender_display_name=str(user.display_name),
                    action_id=action_id,
                    value=value,
                    picked=[str(value) for value in data.get("values") or []]
                    if action_id == PICKS_ACTION
                    else [],
                    message_ref=message_ref,
                    interaction_id=str(interaction.id),
                )
            )
        finally:
            _PRESS_NOTICE.reset(held)
            if card_ref is not None:
                self._pressed_cards.pop(card_ref, None)
        if notices:
            await self._tell_presser(interaction, notices[0])

    async def _acknowledge(
        self, interaction: discord.Interaction, what: str, **how: Any
    ) -> bool:
        """Acknowledge a press, or say why Discord would not take it.

        False means the presser has been shown "This interaction failed" and
        nothing more should be done for the press: there is no longer any way
        to answer them.

        An ERROR only when the refusal is this process's to fix. Discord
        failing on its own side, and a press that has expired or was answered
        elsewhere, are a WARNING, unless the press was already past Discord's
        window when it got here, which is this process running late.
        """
        began = _press_age(interaction)
        try:
            await interaction.response.defer(**how)
        except discord.HTTPException as error:
            ours = began >= _ACK_WINDOW_SECONDS or not (
                error.status >= 500 or error.code in _PRESS_GONE_CODES
            )
            logger.log(
                logging.ERROR if ours else logging.WARNING,
                "Discord would not accept the acknowledgement of %s (guild %s), "
                "so nothing is done and the presser is told the interaction "
                "failed. The acknowledgement was sent %.1fs after the press "
                "and refused %.1fs after it: %s (status %s, code %s)",
                what,
                self._guild_id,
                began,
                _press_age(interaction),
                error.text or "no message",
                error.status,
                error.code,
                exc_info=ours,
            )
            return False
        return True

    async def _handle_activity(
        self, interaction: discord.Interaction, custom_id: str
    ) -> None:
        """Show one reader the tool calls behind a turn's status message.

        Two presses arrive here and they are answered differently. The one on
        the public status opens a private message that did not exist a moment
        ago, so it defers a new response; the one on that private message
        rewrites it, so it defers the update to the message it is on. Both
        acknowledge before any read, because Discord allows three seconds and
        neither the journal nor the permission check is bounded by them.

        A refresh is refused unless the message it arrived on is itself
        private. That is the guard that matters here: an update answers
        whatever message the component was attached to, so a press carrying
        this id from anywhere else would rewrite a channel's status message
        into its tool log. Read off the message Discord names rather than off
        the id, which is the half a client could have chosen.
        """
        channel = interaction.channel
        message = interaction.message
        if channel is None or message is None:
            return
        refreshing = custom_id != _ACTIVITY_VIEW_ID
        if refreshing:
            ref = _parse_refresh_id(custom_id)
            if ref is None:
                return
            if not message.flags.ephemeral:
                logger.warning(
                    "Refusing a refresh of a Switch activity view that arrived "
                    "on public message %s in channel %s: an update would "
                    "rewrite that message.",
                    message.id,
                    channel.id,
                )
                return
        else:
            ref = f"{channel.id}:{message.id}"

        how = {} if refreshing else {"ephemeral": True, "thinking": True}
        if not await self._acknowledge(
            interaction,
            f"a press for activity on message {message.id} in channel {channel.id}",
            **how,
        ):
            return
        await self._show_activity(interaction, ref, from_status=True)

    async def view_activity_of(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """Show one reader the activity behind a message, from its Apps menu.

        Used on a message somebody asked an agent something with, it opens the
        turn that message started — which, once that turn's status has come
        down (`removes_finished_status`), is the only way into it. Used on a status of ours while it runs,
        it is the View activity button by another route. Answered privately
        either way, and checked against the conversation the message is in,
        as the button is.
        """
        if not await self._acknowledge(
            interaction,
            f"View activity on message {message.id} in channel {message.channel.id}",
            ephemeral=True,
            thinking=True,
        ):
            return
        await self._show_activity(
            interaction, f"{message.channel.id}:{message.id}", from_status=False
        )

    async def _show_activity(
        self, interaction: discord.Interaction, ref: str, *, from_status: bool
    ) -> None:
        """Read the turn behind `ref` and put it in front of this reader alone.

        The reader is authorised against the conversation `ref` names, never
        against the one the press arrived from. Only the initial view has those
        two the same; a refresh carries an address, and an address the presser
        supplied is authorised as though it had been typed — otherwise a
        reference to a private thread, pressed from a public one beside it,
        would be read with the public thread's permissions.

        Made again on every press, not once. A private message stays on the
        screen after the reader has lost the conversation it came from, and a
        refresh is a fresh read rather than the continuation of an older one.

        Everything that can go wrong is said rather than left silent. A button
        that answers with nothing reads as Discord having dropped the press,
        and the reader would go on pressing it.

        Said as what it is, too. Only a reference that names no conversation,
        and a conversation Discord answers 404 for, are gone; a bridge that
        cannot reach the log, or cannot resolve a channel it was given, has a
        problem of its own and the turn is still there. Retiring it in the
        reader's mind is the one answer they cannot come back from.
        """
        resolve = self._resolve_activity
        location_id = _conversation_in(ref)
        if location_id is None:
            await self._privately(interaction, ACTIVITY_GONE, ref)
            return
        if resolve is None:
            logger.warning(
                "A Discord activity view was pressed on message %s, but this "
                "bridge has nothing to read the log with, so it is refused.",
                ref,
            )
            await self._privately(interaction, ACTIVITY_FAILED, ref)
            return
        try:
            location = await self._get_channel(location_id)
        except discord.NotFound:
            await self._privately(interaction, ACTIVITY_GONE, ref)
            return
        except (discord.HTTPException, RuntimeError) as error:
            logger.warning(
                "Discord would not say what channel %s is (%s), so the activity "
                "behind message %s is not shown.",
                location_id,
                error,
                ref,
            )
            await self._privately(interaction, ACTIVITY_FAILED, ref)
            return
        refusal = await self._still_reads(location, interaction.user)
        if refusal is not None:
            await self._privately(interaction, refusal, ref)
            return
        parent_id = getattr(location, "parent_id", None)
        channel_id = str(parent_id if parent_id is not None else location.id)
        try:
            snapshot = await resolve(channel_id, ref)
        except Exception:
            logger.exception(
                "Reading the activity behind message %s in Discord channel %s "
                "failed, so the reader is told rather than left waiting.",
                ref,
                channel_id,
            )
            await self._privately(interaction, ACTIVITY_FAILED, ref)
            return
        if snapshot is None:
            missing = ACTIVITY_GONE if from_status else _NO_ACTIVITY_HERE
            await self._privately(interaction, missing, ref)
            return
        await self._privately(
            interaction, self._activity_text(snapshot, from_status=from_status), ref
        )

    def _activity_text(self, snapshot: ActivitySnapshot, *, from_status: bool) -> str:
        """The tool log, and when it was read.

        The time is Discord's own relative stamp, which the client rewrites as
        it ages: a view left open says "20 minutes ago" without anything here
        having to refresh it, so a reader can tell a stale snapshot from a
        current one before deciding whether to press.

        `from_status` is a reader who opened it from a running turn's line,
        which goes away when the turn ends well (`removes_finished_status`).
        They are told where the log will be then, at the moment they have
        shown they want it: the Apps menu is otherwise easy never to find.
        """
        stamp = f"Read <t:{int(snapshot.read_at.timestamp())}:R>"
        if from_status and snapshot.turn.status not in TURN_ENDED:
            stamp = f"{stamp}\n{_SUBTEXT}{_LOG_STAYS_HINT}"
        body = activity_log(
            snapshot.items,
            snapshot.turn,
            escape=self._rich_escape,
            limit=max(1, MAX_MESSAGE - len(stamp) - 1),
            markup=self.rich_markup(),
            elapsed_seconds=snapshot.elapsed_seconds,
            heading=True,
        )
        return f"{body}\n{stamp}"

    async def _privately(
        self,
        interaction: discord.Interaction,
        text: str,
        ref: str,
    ) -> None:
        """Answer the press in the private message it has already deferred.

        `edit_original_response` rather than a follow-up, for both kinds of
        press: after the initial view's deferral the original response is the
        empty private message Discord is already showing, and after a
        refresh's it is the private message the button sits on. A follow-up
        would leave the first standing and stack a second copy under it.
        """
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label=_REFRESH_LABEL,
                custom_id=_refresh_id(ref),
                style=discord.ButtonStyle.secondary,
            )
        )
        view.stop()
        try:
            await interaction.edit_original_response(content=text, view=view)
        except discord.HTTPException as error:
            logger.warning(
                "Discord would not carry the activity view for message %s (%s).",
                ref,
                error,
            )

    async def _still_reads(self, channel: Any, user: Any) -> str | None:
        """Why this reader may not see the conversation a turn is in, or None.

        A channel outside any guild has no permissions to consult: who may
        read it is exactly who is in it, so that is what is asked. A private
        thread is the case a channel's permissions cannot answer on their own:
        everyone who can see the parent passes that check, and only membership
        of the thread says who is actually in it.

        Refused where the answer cannot be established. A destination this
        cannot ask about is one nothing here can say a reader may see, and the
        reader is told that rather than shown the log on the strength of not
        having been able to check.

        Which refusal is returned is the fact that was actually established. A
        request that failed establishes nothing about the reader at all, and
        telling somebody they cannot read a conversation on the strength of a
        call that never came back is a claim nothing checked. Nor is the status
        enough on its own: a 404 on these routes is about the member, the guild
        or the channel, and only the first is about the reader. It is read for
        which, because "you are not in it" and "the bot cannot find it" are the
        reader's problem and ours respectively.
        """
        guild = getattr(channel, "guild", None)
        if guild is None:
            return self._is_recipient(channel, user)
        permissions_for = getattr(channel, "permissions_for", None)
        if permissions_for is None:
            logger.warning(
                "Cannot establish who may read Discord channel %s, so an "
                "activity view of it is refused.",
                getattr(channel, "id", "?"),
            )
            return ACTIVITY_AUDIENCE_UNKNOWN
        member = guild.get_member(user.id)
        if member is None:
            try:
                member = await guild.fetch_member(user.id)
            except discord.NotFound as error:
                if error.code == _UNKNOWN_MEMBER_CODE:
                    return ACTIVITY_NOT_A_MEMBER
                logger.warning(
                    "Discord answered 404 %s for user %s in guild %s, which is "
                    "not an answer about the user, so an activity view of "
                    "channel %s is refused.",
                    error.code,
                    user.id,
                    getattr(guild, "id", "?"),
                    getattr(channel, "id", "?"),
                )
                return ACTIVITY_AUDIENCE_UNKNOWN
            except discord.HTTPException as error:
                logger.warning(
                    "Discord would not say whether user %s is in guild %s (%s), "
                    "so an activity view of channel %s is refused.",
                    user.id,
                    getattr(guild, "id", "?"),
                    error,
                    getattr(channel, "id", "?"),
                )
                return ACTIVITY_AUDIENCE_UNKNOWN
        allowed = permissions_for(member)
        if not (allowed.view_channel and allowed.read_message_history):
            return ACTIVITY_UNREADABLE
        is_private = getattr(channel, "is_private", None)
        if is_private is None or not is_private():
            return None
        if allowed.manage_threads:
            return None
        try:
            await channel.fetch_member(user.id)
        except discord.NotFound as error:
            if error.code == _UNKNOWN_MEMBER_CODE:
                return ACTIVITY_NOT_A_MEMBER
            logger.warning(
                "Discord answered 404 %s for user %s in thread %s, which is not "
                "an answer about the user, so an activity view of it is refused.",
                error.code,
                user.id,
                getattr(channel, "id", "?"),
            )
            return ACTIVITY_AUDIENCE_UNKNOWN
        except discord.HTTPException as error:
            logger.warning(
                "Discord would not say whether user %s is in thread %s (%s), so "
                "an activity view of it is refused.",
                user.id,
                getattr(channel, "id", "?"),
                error,
            )
            return ACTIVITY_AUDIENCE_UNKNOWN
        return None

    def _is_recipient(self, channel: Any, user: Any) -> str | None:
        """Why this reader is not one of the people a guildless channel is between.

        Asked rather than taken as read. The address that named this channel
        came off a press, and the whole point of checking here is that an
        address is not evidence of anything — a branch that answered "yes"
        because there were no permissions to consult would be the one place
        the check could be steered into.
        """
        recipients = getattr(channel, "recipients", None)
        if recipients is None:
            sole = getattr(channel, "recipient", None)
            recipients = [sole] if sole is not None else None
        if recipients is None:
            logger.warning(
                "Cannot establish who is in Discord channel %s, so an "
                "activity view of it is refused.",
                getattr(channel, "id", "?"),
            )
            return ACTIVITY_AUDIENCE_UNKNOWN
        if any(getattr(person, "id", None) == user.id for person in recipients):
            return None
        return ACTIVITY_NOT_A_MEMBER

    async def _tell_presser(
        self, interaction: discord.Interaction, notice: str
    ) -> None:
        """Say why an answer did not land, to the person who pressed and no one else.

        A refusal from Discord is logged and left. Nothing downstream waits on
        this, and the answer it would have explained has already been decided
        either way.
        """
        try:
            if interaction.response.is_done():
                await interaction.followup.send(notice, ephemeral=True)
            else:
                await interaction.response.send_message(notice, ephemeral=True)
        except discord.HTTPException as error:
            logger.warning(
                "Discord would not carry the reply to a press (%s). The notice "
                "went unsaid: %s",
                error,
                notice,
            )

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """Tell one person something about the answer they gave a card, where
        only they can see it.

        A press is told in a follow-up to the press itself: visible to them
        alone, which costs the channel nothing and reaches them without the bot
        having to be able to open a DM with them.

        A typed message has no press to follow up, and nothing but an
        interaction gives a bot a reply in a channel that one member alone
        sees, so it is told the way `private_notice_delivery` says: a direct
        message from the bot. Someone who takes no direct messages from the
        server's members is told beside the card instead (`_tell_beside_card`),
        where everyone reading sees it. In a DM the card's own channel is
        already private, so that is where it goes.

        Never raises, for the base's reason: this runs on the inbound path of
        every message, ahead of the relay.
        """
        notices = _PRESS_NOTICE.get()
        if notices is not None:
            notices.append(text)
            return
        try:
            target = await self._get_channel(int(channel_id))
            lobby = self._channel_type_of(target) == "lobby"
        except Exception:
            logger.warning(
                "Could not tell whether Discord channel %s is a DM; telling %s "
                "about their answer by direct message.",
                channel_id,
                actor_ref,
                exc_info=True,
            )
            lobby = False
        if not lobby:
            try:
                await self.notify_privately(
                    channel_id=channel_id,
                    channel_name=None,
                    user_id=actor_ref,
                    content=self.escape_label_for_body(text),
                    thread_root_id=thread_ref,
                )
                return
            except PrivateNoticeRefused as refused:
                logger.warning(
                    "Discord would not let the bot reach %s privately (%s): "
                    "telling them beside the card in channel %s instead, where "
                    "everyone reading sees it",
                    actor_ref,
                    refused,
                    channel_id,
                )
            except Exception:
                logger.warning(
                    "Could not tell %s privately on Discord: telling them beside "
                    "the card in channel %s instead, where everyone reading sees it",
                    actor_ref,
                    channel_id,
                    exc_info=True,
                )
        await self._tell_beside_card(
            channel_id, actor_ref, actor_name, thread_ref, text
        )

    async def _tell_beside_card(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """`tell_actor` in public: in the card's thread where it has one,
        otherwise in the channel the card is in, never in a thread made for it.

        `thread_ref` is the thread's root or, for a card at the channel root,
        the card itself, and the two cannot be told apart by their shape, so
        the question is put to Discord: is there a thread under that message.
        Opening one under a card at the channel root to hold one notice would
        be a sidebar entry and a subscription for everyone in the channel.

        Named, because everyone reading it needs to know whose answer this is.
        A thread Discord will not say anything about is left alone rather than
        swapped for the channel: it may be private, and its parent is then a
        different audience.
        """
        place: str | None = None
        if thread_ref is not None:
            try:
                thread = await self._reachable_thread(int(channel_id), thread_ref, text)
            except Exception as error:
                logger.warning(
                    "Could not tell %s in %s about their answer: Discord will not "
                    "say what is under %s (%s). The notice was: %s",
                    actor_ref,
                    channel_id,
                    thread_ref,
                    error,
                    text,
                )
                return
            place = thread_ref if thread is not None else None
        notice = (
            f"{self.escape_label_for_body(actor_name)}: "
            f"{self.escape_label_for_body(text)}"
        )
        try:
            await self.admin_message(channel_id, notice, place)
        except Exception as error:
            logger.warning(
                "Could not tell %s in %s about their answer: %s. The notice was: %s",
                actor_ref,
                channel_id,
                error,
                text,
            )

    # ── Slash commands ───────────────────────────────────────────────────────

    async def _handle_slash_command(
        self,
        interaction: discord.Interaction,
        command: InRoomCommand,
        values: dict[str, Any],
    ) -> None:
        """Translate a native Discord slash command into a Switch in-room command.

        `/reset @agent` maps 1:1 onto `!reset @agent`: the slash name IS the
        in-room command name, and the declared options are reassembled into the
        same positional args string, so the invocation reaches the very same
        dispatcher a typed `!`-command reaches.

        Two Discord constraints set the order of what follows. An interaction
        must be acknowledged within ~3 seconds; and a command's result never
        comes back down this call — the admin client answers with a room message
        that reaches the channel later, outbound. So there is nothing to defer
        *for*: the ack goes out first, before any Switch work.

        The ack is public, as the Slack slash path's notice is, because a slash
        invocation is otherwise invisible to the channel: it is the command's
        own post, the one a typed `!reset @agent` would have been, and the
        result is posted after it the way a typed command's is, in the channel
        or in the thread the command was run in (`answer_thread`), never in a
        thread opened for it. The ack says the command is running until it is
        in the room, and is then left as the invocation alone: nothing reads as
        unfinished once the result is there, and nothing claims an outcome the
        result may contradict, since a command refused for its room is handed
        over as well. The result cannot become the ack instead: each is a room
        event with a post of its own.
        """
        # An option is a text field, and Discord offers its `@` autocomplete
        # inside one — so picking the agent from the menu submits the raw
        # `<@&123>` markup rather than the name it renders as. The commands
        # downstream read names, and every other inbound path already goes
        # through this, so a slash argument does too.
        values = {
            name: self.translate_inbound(value) if isinstance(value, str) else value
            for name, value in values.items()
        }
        shown = self._format_invocation(command, values)

        # Reassembly is pure and instant, so it runs before the ack: a bad
        # argument is the invoker's typo, and it reads better as an ephemeral
        # refusal than as a "Running…" notice the channel sees and then watches
        # turn into an error.
        try:
            args = reassemble_args(command.args_spec, values)
        except SlashArgError as e:
            await self._reject_slash(interaction, shown, str(e))
            return

        if command.name in ACCOUNT_COMMANDS:
            await self._run_account_command(interaction, command.name, args, shown)
            return

        try:
            await interaction.response.send_message(f"⚙️ Running `{shown}`…")
        except discord.HTTPException:
            logger.exception("Failed to acknowledge Discord slash command %s", shown)
            return

        try:
            await self._dispatch_slash_command(
                interaction, command.name, args, reply_ref=None
            )
        except Exception:
            logger.exception("Failed to dispatch Discord slash command %s", shown)
            await self._report_slash_failure(interaction, shown)
            return
        try:
            await interaction.edit_original_response(content=f"⚙️ `{shown}`")
        except discord.HTTPException as error:
            logger.warning(
                "Discord would not finish the acknowledgement of the slash command "
                "%s (%s), so it still says the command is running",
                shown,
                error,
            )

    async def _run_account_command(
        self,
        interaction: discord.Interaction,
        command_name: str,
        args: str,
        shown: str,
    ) -> None:
        """Run an account command so that only its sender sees it, answered
        by the bridge itself (`answer_command`).

        No "Running" notice: it would show the channel a link code. The ack is
        private instead, and the interaction is held under its id for as long
        as the dispatch runs, which is when the bridge answers. Never longer:
        Discord takes an answer to an interaction for fifteen minutes, so one
        still held after its dispatch is one nothing can use.
        """
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.HTTPException:
            logger.exception(
                "Failed to acknowledge Discord slash command /%s", command_name
            )
            return

        reply_ref = str(interaction.id)
        self._held_commands[reply_ref] = interaction
        try:
            await self._dispatch_slash_command(
                interaction, command_name, args, reply_ref=reply_ref
            )
        except Exception:
            logger.exception(
                "Failed to dispatch Discord slash command /%s", command_name
            )
            await self._report_slash_failure(interaction, shown)
        finally:
            self._held_commands.pop(reply_ref, None)

    async def _dispatch_slash_command(
        self,
        interaction: discord.Interaction,
        command_name: str,
        args: str,
        *,
        reply_ref: str | None,
    ) -> None:
        """Hand a slash command to the bridge as the command a typed one is.

        `reply_ref` is set for a command acknowledged privately, which has no
        message of its own; every other has its public acknowledgement as its
        post, which is what its result answers.
        """
        if self._on_command is None:
            raise RuntimeError("Discord adapter is not started")
        channel = interaction.channel
        if channel is None:
            raise RuntimeError("Discord interaction carried no channel")

        # A slash command run inside a thread bridges into the PARENT channel's
        # room and threads under the thread's root, exactly as a typed command
        # in that thread does.
        parent_id = getattr(channel, "parent_id", None)
        if parent_id is not None:
            channel_id = str(parent_id)
            root_id: str | None = f"{parent_id}:{channel.id}"
            channel_name = getattr(getattr(channel, "parent", None), "name", None)
        else:
            channel_id = str(channel.id)
            root_id = None
            channel_name = getattr(channel, "name", None)

        message_ref: str | None = None
        if reply_ref is None:
            original = await interaction.original_response()
            message_ref = f"{original.channel.id}:{original.id}"
        user = interaction.user
        username = str(user.name)
        self._user_names[user.id] = username
        self._username_to_id[username] = user.id

        await self._on_command(
            InboundCommand(
                channel_id=channel_id,
                channel_type=self._channel_type_of(channel),
                sender_id=str(user.id),
                sender_name=username,
                command=command_name,
                args=args,
                message_ref=message_ref,
                root_id=root_id,
                channel_name=channel_name,
                reply_ref=reply_ref,
                only_this_app=True,
            )
        )

    @staticmethod
    def _format_invocation(command: InRoomCommand, values: dict[str, Any]) -> str:
        """Render the invocation for echoing back, in declared argument order."""
        given = [
            str(values[arg.name]).strip()
            for arg in command.args_spec
            if values.get(arg.name) is not None and str(values[arg.name]).strip()
        ]
        return f"/{command.name}" + (f" {' '.join(given)}" if given else "")

    async def _reject_slash(
        self, interaction: discord.Interaction, shown: str, reason: str
    ) -> None:
        """Refuse an invocation before dispatch, visibly to whoever ran it."""
        try:
            await interaction.response.send_message(
                f"⚠️ Could not run `{shown}` — {reason}", ephemeral=True
            )
        except discord.HTTPException:
            logger.exception("Failed to report bad arguments for %s", shown)

    async def _report_slash_failure(
        self, interaction: discord.Interaction, shown: str
    ) -> None:
        """Rewrite the acknowledgement into a visible failure.

        A slash command that appears to do nothing is worse than one that
        errors; the ack has already gone out by this point, so there is always a
        message to turn into the failure. It says what happened in words for
        the person who ran it. The exception is the caller's to log: it is
        written for whoever reads the server's logs, and may name things the
        channel has no business seeing.
        """
        try:
            await interaction.edit_original_response(
                content="⚠️ Something went wrong on Switch's side while running "
                f"`{shown}`, so it may not have gone through. Try again in a "
                "moment, and if it keeps happening, tell whoever runs Switch here."
            )
        except discord.HTTPException:
            logger.exception("Failed to report failure of %s back to Discord", shown)

    # ── Attachments ──────────────────────────────────────────────────────────

    @staticmethod
    def _pending_files(files: list[Any]) -> list[PendingFile]:
        """The files of a Discord message, whatever the type, for the bridge
        to download once it has admitted the message
        (`download_inbound_file`)."""
        pending: list[PendingFile] = []
        for file in files:
            size = getattr(file, "size", None)
            pending.append(
                PendingFile(
                    filename=str(getattr(file, "filename", "") or "file"),
                    mimetype=str(getattr(file, "content_type", "") or "")
                    or "application/octet-stream",
                    size=size if isinstance(size, int) else None,
                    source=str(getattr(file, "url", "") or ""),
                )
            )
        return pending

    async def download_inbound_file(self, file: PendingFile) -> Attachment:
        """Fetch a file from Discord's file host, a chunk at a time, stopping
        at the size limit. Refuses any other host: the URL is read out of an
        event rather than built here."""
        url = file.source
        if not _is_discord_file_url(url):
            raise ValueError(f"{url!r} is not a Discord file URL")
        async with (
            httpx.AsyncClient(follow_redirects=False) as client,
            client.stream("GET", url) as resp,
        ):
            resp.raise_for_status()
            data = await read_capped(resp.aiter_bytes(), self._max_attachment_bytes)
        return Attachment(filename=file.filename, mimetype=file.mimetype, data=data)

    # ── Webhooks & channels ──────────────────────────────────────────────────

    async def _get_channel(self, channel_id: int) -> Any:
        """The channel, refused if it is in another guild.

        Every path to a channel comes through here — binding, sending, webhooks,
        threads — so a bridge reaches no guild but its own even if something
        above it names one.
        """
        client = self._require_client()
        channel = client.get_channel(channel_id)
        if channel is None:
            channel = await client.fetch_channel(channel_id)
        guild = getattr(channel, "guild", None)
        guild_id = getattr(guild, "id", getattr(channel, "guild_id", None))
        if guild_id is not None and guild_id != self._guild_id:
            raise ChannelNotBindable(
                f"Discord channel {channel_id} is not in this messaging app's server."
            )
        return channel

    async def _get_guild(self) -> Any:
        client = self._require_client()
        guild = client.get_guild(self._guild_id)
        if guild is None:
            guild = await client.fetch_guild(self._guild_id)
        return guild

    @staticmethod
    async def _get_member(guild: Any, user_external_id: str) -> Any:
        member = guild.get_member(int(user_external_id))
        if member is None:
            member = await guild.fetch_member(int(user_external_id))
        return member

    async def _get_webhook(self, channel_id: int) -> discord.Webhook:
        return await self._named_webhook(channel_id, _WEBHOOK_NAME)

    async def _publication_webhook(self, channel_id: int) -> discord.Webhook:
        """The webhook nothing but a session publication is ever sent through.

        A second webhook in the same channel, for one reason: it is the only
        thing about a Discord message that says who wrote it and cannot be
        written by anyone else. Recovery has to find a status or a card again
        after a send whose outcome was lost, and it has nothing but the channel
        history to look in. Sharing the agents' webhook made the sender useless
        as evidence — every relayed reply came from it too, so an agent that
        merely talked about a request looked exactly like the card, and
        adopting one would have redrawn a sentence as a settled question.

        Nobody but this method posts here, so anything found on it is a
        publication. Guilds only: a DM has no webhooks at all.
        """
        return await self._named_webhook(channel_id, _PUBLICATION_WEBHOOK_NAME)

    async def _named_webhook(self, channel_id: int, name: str) -> discord.Webhook:
        cached = self._webhooks.get((channel_id, name))
        if cached is not None:
            return cached

        channel = await self._get_channel(channel_id)
        webhook: discord.Webhook | None = None
        for existing in await channel.webhooks():
            if existing.name == name and existing.token:
                webhook = existing
                break
        if webhook is None:
            # Minted here, so it is this application's by construction.
            webhook = await channel.create_webhook(name=name)
            owned = True
        else:
            owned = self._application_owns(webhook)

        self._webhooks[(channel_id, name)] = webhook
        self._webhook_ids.add(webhook.id)
        if owned:
            self._owned_webhooks.add(webhook.id)
        elif name == _PUBLICATION_WEBHOOK_NAME:
            logger.warning(
                "The %r webhook in Discord channel %s was made by somebody "
                "other than this application, so Discord will not let it carry "
                "buttons: a request card posted there can only be answered by "
                "typing. It is used anyway, because a webhook may only edit and "
                "delete the messages it sent itself and swapping it would strand "
                "every card already posted through it. Deleting it in the "
                "channel's settings lets the bridge mint its own.",
                name,
                channel_id,
            )
        return webhook

    def _application_owns(self, webhook: discord.Webhook) -> bool:
        """Whether Discord will let this webhook carry interactive components.

        Only a webhook an application owns may send them; one a person made in
        the channel's settings has its components dropped on the way out, so a
        card posted through it would arrive with the question and no buttons.
        Finding a webhook by name is no evidence either way — the name is
        whatever it was called.

        Discord names the owner twice over: as `application_id`, which
        discord.py does not carry onto the object, and as the account that
        created it, which it does. For a webhook a bot created those are the
        same application, so the creator is the probe. It is only filled in on
        a webhook read through the channel, which is how this bridge reads
        them; one fetched by its token says nothing about who made it.
        """
        creator = getattr(webhook, "user", None)
        bot_user_id = self._require_connection().bot_user_id
        return creator is not None and bool(bot_user_id and creator.id == bot_user_id)

    def _offers_buttons(self, channel_id: int) -> bool:
        """Whether a card published in this guild channel may have buttons.

        Answered from what `_publication_webhook` already resolved, so this
        stays synchronous and costs nothing: the caller has resolved the
        webhook by the time it draws.
        """
        webhook = self._webhooks.get((channel_id, _PUBLICATION_WEBHOOK_NAME))
        return webhook is not None and webhook.id in self._owned_webhooks

    async def thread_exists_under(self, channel_id: str, root_ref: str) -> bool:
        """Whether a thread hangs from the message `root_ref`.

        A Discord thread is a channel whose id is the id of the message it
        was started from, so this looks that channel up: in the client's
        cache, then from Discord, whose "unknown channel" is the answer that
        there is none. A post that is itself inside a thread (its ref names a
        channel other than this one) is in a conversation already.

        Anything else Discord says is not that answer, and is taken as a
        thread being there, with a warning: the thread may be private, and
        posting in the channel instead would put that conversation in front
        of everyone in it. The answer then goes the way a threaded reply
        always has.
        """
        location, _ = self._parse_message_ref(root_ref)
        if location and location != channel_id:
            return True
        thread_id = self._thread_channel_id(root_ref)
        if thread_id is None:
            logger.warning(
                "Cannot tell whether a thread hangs from %s in Discord channel "
                "%s: the ref names no message. Answering in its thread rather "
                "than in the channel",
                root_ref,
                channel_id,
            )
            return True
        try:
            client = self._require_client()
            if client.get_channel(thread_id) is not None:
                return True
            await client.fetch_channel(thread_id)
        except discord.NotFound:
            return False
        except Exception as error:
            logger.warning(
                "Discord would not say whether a thread hangs from %s in channel "
                "%s (%s). Answering in its thread rather than in the channel, "
                "which may be a wider audience than that thread",
                root_ref,
                channel_id,
                error,
            )
        return True

    async def _ensure_thread(self, channel_id: int, thread_root_ref: str) -> Any:
        """Resolve (creating if needed) the Discord thread rooted at the given
        external message ref, for posting a threaded reply.

        On Discord a thread is a channel whose id equals the id of the message
        it was created from, so an existing thread is a straight channel
        lookup. When none exists yet, one is created from the root message,
        named from its text (`_thread_title`) and archived after an hour
        without a message, so it leaves the sidebar of everyone it was added
        to once the exchange is over.
        """
        _, root_mid = self._parse_message_ref(thread_root_ref)
        root_message_id = int(root_mid if root_mid else thread_root_ref)

        client = self._require_client()
        thread = client.get_channel(root_message_id)
        if thread is not None:
            return thread

        channel = await self._get_channel(channel_id)
        name = "Switch thread"
        root_message = None
        try:
            root_message = await channel.fetch_message(root_message_id)
            name = _thread_title(root_message) or name
        except discord.HTTPException:
            pass

        try:
            if root_message is not None:
                return await root_message.create_thread(
                    name=name, auto_archive_duration=_THREAD_ARCHIVES_AFTER_MINUTES
                )
            return await channel.get_partial_message(root_message_id).create_thread(
                name=name, auto_archive_duration=_THREAD_ARCHIVES_AFTER_MINUTES
            )
        except discord.HTTPException:
            # A thread already exists for this message — fetch it by id.
            return await client.fetch_channel(root_message_id)

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _parse_message_ref(message_ref: str) -> tuple[str, str]:
        parts = message_ref.split(":", 1)
        if len(parts) != 2:
            logger.error("Invalid Discord message ref format: %s", message_ref)
            return "", ""
        return parts[0], parts[1]


# How long a thread Switch opens stays in the sidebar after its last message,
# in minutes: the shortest of the durations Discord offers.
_THREAD_ARCHIVES_AFTER_MINUTES: Literal[60] = 60

# A user, role or channel mention as Discord writes it in a message's text, and
# a custom emoji (`<:name:id>`, `<a:name:id>` when animated).
_MENTION_TOKEN = re.compile(r"<(?:@[!&]?|#)\d+>|<a?:\w+:\d+>")
# A masked link, `[label](url)`, which reads as its label.
_MASKED_LINK = re.compile(r"\[([^\]]*)\]\(<?[^)\s]*>?\)")
# Block markup at the start of a line: a heading or subtext, a quote, a list item.
_LINE_MARKUP = re.compile(
    r"^[ \t]*(?:#{1,3}[ \t]+|-#[ \t]+|>>>[ \t]?|>[ \t]?|[-*+][ \t]+|\d+\.[ \t]+)",
    re.MULTILINE,
)
# Bold, underline, strikethrough, spoiler and code markers, which never belong
# to a word.
_PAIRED_MARKUP = re.compile(r"\*\*|__|~~|\|\||`+")
# A single `*` or `_` of emphasis, at the edge of a word: the one inside
# `snake_case` or `2*3` stays.
_EMPHASIS = re.compile(r"(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w)")
# What an emoji is made of: the symbol itself, a skin tone, the variation
# selector that asks for colour, a keycap, the joiner between parts.
_EMOJI_CATEGORIES = frozenset({"So", "Sk", "Mn", "Me", "Cf"})


def _thread_title(message: Any) -> str:
    """A thread's name from the message it starts at, as plain text: mentions
    as people read them (`@name`, `#channel`), any Discord could not resolve
    dropped, no Markdown, no emoji in front of the first word, at most 60
    characters."""
    text = _LINE_MARKUP.sub("", str(message.clean_content or ""))
    text = _MASKED_LINK.sub(r"\1", _MENTION_TOKEN.sub("", text))
    text = _EMPHASIS.sub("", _PAIRED_MARKUP.sub("", text))
    text = " ".join(text.split())
    start = 0
    while start < len(text) and (
        text[start].isspace() or unicodedata.category(text[start]) in _EMOJI_CATEGORIES
    ):
        start += 1
    return text[start:][:60].rstrip()

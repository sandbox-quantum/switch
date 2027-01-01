from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal, NoReturn
from urllib.parse import urlsplit

import aiohttp
import httpx
from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic.json_schema import SkipJsonSchema
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.web.async_client import AsyncWebClient

from switch_core.bridges.collaboration.adapter import (
    ActivityMark,
    AgentIdentity,
    AgentIdentityConflict,
    MessagePartlySent,
    PlatformAdapter,
    PlatformThrottled,
    RefusalKind,
    RemovalFailed,
    RequestCard,
    RichContent,
    RichContentFailed,
    RichContentFailedAfterPost,
    RichContentThrottled,
    RichContentThrottledAfterPost,
    RichContentWedged,
    TurnActivity,
    failure_without_message,
)
from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.cooldown import Cooldown
from switch_core.bridges.collaboration.inbound_files import read_capped
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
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
    OutboundAttachment,
    PendingFile,
    PrivateNoticeDelivery,
    RetireOutcome,
    SecretForm,
    error_kind_for_status,
)
from switch_core.bridges.collaboration.session.renderers import (
    PICKS_ACTION,
    position_action,
)
from switch_core.bridges.collaboration.session.renderers.slack import (
    STREAM_SLOTS,
    SlackMessage,
    render_activity,
    render_activity_plan,
    render_activity_stream,
    render_attention,
    render_request,
    render_turn_with_request,
    ticked_positions,
    with_mention,
)
from switch_core.bridges.collaboration.slack.agent_groups import (
    SlackAgentGroupDirectory,
)
from switch_core.bridges.collaboration.slack.api_base import slack_client_kwargs
from switch_core.bridges.collaboration.slack.app_home import (
    HOME_VIEW_VERSION,
    home_view,
)
from switch_core.bridges.collaboration.slack.avatar import (
    on_slack_background,
    slack_icon_argument,
)
from switch_core.bridges.collaboration.slack.mrkdwn import (
    escape_body_markup,
    escape_mrkdwn,
)
from switch_core.bridges.collaboration.slack.ui_blocks import ui_spec_to_blocks
from switch_core.chat_account_links import ACCOUNT_COMMANDS
from switch_core.clients.mentions import sub_outside_inline_code
from switch_core.outbound import OutboundPolicy
from switch_core.room_wide_mention import (
    CODE_AND_URLS,
    defuse_mass_mention_words_in_prose,
)
from switch_core.sessions.contract import TURN_ENDED
from switch_core.ui_spec import UI_ACTION_PREFIX, UISpec

logger = logging.getLogger(__name__)

# A channel-wide mention in Slack's own syntax, with or without the `|label`
# a client may add. `group` is the legacy name for `channel` in a private one.
_SLACK_MASS_MENTION = re.compile(
    r"<(!(?:channel|here|everyone|group)(?:\|[^>]*)?)>", re.IGNORECASE
)

# The same mention as it arrives, read back to the word a person typed. A raw
# `<!channel>` in delivered text is always a real mention: Slack escapes a `<`
# a person types, so nobody can write one by hand.
_SLACK_MASS_MENTION_WORD = re.compile(
    r"<!(channel|here|everyone|group)(?:\|[^>]*)?>", re.IGNORECASE
)

# A channel link, `<#C123|general>`. The label may be empty (`<#C123|>`).
_SLACK_CHANNEL_LINK = re.compile(r"<#([A-Z0-9]+)(?:\|([^>]*))?>")

# The only three characters Slack escapes in the text it delivers.
_SLACK_ENTITY = re.compile(r"&(amp|lt|gt);")
_SLACK_ENTITY_CHARS = {"amp": "&", "lt": "<", "gt": ">"}

# Stamped on the description of every user group we mint for an agent, so a
# reload can tell ours apart from the workspace's own groups.
_AGENT_GROUP_MARKER = "Switch agent — "

# How long an event from Socket Mode may take to be stored before it is
# acknowledged anyway. Slack sends an event again unless it is acknowledged
# within three seconds; the rest is left for the acknowledgement to arrive.
SOCKET_ACK_WITHIN_SECONDS = 2.0

# A read-back reads a channel this many posts a page, newest first, and reads
# channels for this long in all (`SlackAdapter.read_back`).
_READ_BACK_PAGE = 200
_READ_BACK_SECONDS = 10.0

# User group calls are rate-limited at roughly 20/minute, and the Slack client
# retries connection errors but not throttling.
_RATE_LIMIT_MAX_ATTEMPTS = 5
_PROVISIONING_GAVE_UP = (
    "Some agents may have no user group and so will not autocomplete; restart "
    "the bridge to finish provisioning."
)
_RATE_LIMIT_DEFAULT_DELAY = 30

# The group sweep (`SlackAdapter._sweep_agent_groups`): the pause between
# disables, within Slack's `usergroups.disable` allowance; how often it runs
# unasked; and how soon a failed pass is tried again.
_GROUP_SWEEP_PACE_SECONDS = 3.0
_GROUP_SWEEP_EVERY_SECONDS = 3600.0
_GROUP_SWEEP_RETRY_SECONDS = 600.0

# Slack's answers, to an org-wide token, that one workspace of the org is out
# of its reach: the sweep skips that workspace until it is back, rather than
# failing the pass and retrying every few minutes.
_WORKSPACE_OUT_OF_REACH_ERRORS = {
    "team_access_not_granted": (
        "the org-wide app has not been granted this workspace; add it to the "
        "workspace in the org's admin settings."
    ),
    "target_team_not_on_org": "this workspace is no longer part of the org.",
    "invalid_team": "Slack does not know this workspace any more.",
}

# An org-wide install asks Slack which workspaces it was added to
# (`auth.teams.list`) at start, and again when its answer is this old: an Org
# Admin adds the app to another workspace in Slack's admin settings, and
# nothing tells a Socket Mode app that happened.
_ORG_TEAMS_PAGE = 100
_ORG_TEAMS_MAX_AGE_SECONDS = 300.0

# A message is posted as many messages of at most this much text: Slack
# refuses longer text (`msg_too_long`). Slack may count a part longer than
# Python does, so a part it still calls too long is split again at the 4,000
# characters Slack recommends a message keep to.
_MESSAGE_TEXT_MAX = 40_000
# The most text one section block takes.
_SECTION_TEXT_MAX = 3000
_MESSAGE_TEXT_RECOMMENDED = 4_000

# Every attempt at one post, the first included, while Slack answers
# `ratelimited`. Each waits the `Retry-After` Slack names, and the room's
# delivery waits with it, so the bound is small: past it the post is handed
# back to be posted later (`SlackStillRateLimited`).
_SEND_ATTEMPTS = 3

# These responses confirm that Slack rejected the format before publication.
# Never retry an uncertain delivery as another message merely to change format.
_BLOCK_FORMAT_ERRORS = {"invalid_blocks", "invalid_blocks_format", "block_mismatch"}
_SLACK_UNCERTAIN_POST_ERRORS = {
    "internal_error",
    "fatal_error",
    "request_timeout",
    "service_unavailable",
}


def _publication_metadata(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    for block in blocks:
        marker = block.get("block_id", "")
        if isinstance(marker, str) and marker.startswith("switch-request:"):
            return {
                "metadata": {
                    "event_type": "switch_publication",
                    "event_payload": {"token": marker.removeprefix("switch-request:")},
                }
            }
    return {}


# Slack refusals that mean this workspace cannot host agent user groups at all,
# rather than that one particular call went wrong. Each maps to what an operator
# would have to change to get autocomplete working.
_USERGROUPS_UNAVAILABLE_ERRORS = {
    "permission_denied": (
        "this workspace restricts managing user groups to admins — allow the "
        "Switch bot to manage them under Workspace settings → Roles & "
        "permissions → Account types."
    ),
    "no_permission": (
        "this workspace restricts managing user groups to admins — allow the "
        "Switch bot to manage them under Workspace settings → Roles & "
        "permissions → Account types."
    ),
    "plan_upgrade_required": ("user groups need a paid Slack plan (Pro or above)."),
    "paid_teams_only": ("user groups need a paid Slack plan (Pro or above)."),
    "missing_scope": (
        "the Slack app is missing the usergroups:read / usergroups:write "
        "scopes — reinstall it with the scopes from SLACK_SETUP.md."
    ),
    # Not Slack's: Switch's own word for an org-wide install it cannot place
    # the groups of (`SlackAdapter._home_team`).
    "no_home_workspace": (
        "the app is installed across an Enterprise org and added to more than "
        "one of its workspaces, and nobody said which one holds the groups — "
        "set Home workspace on the messaging app."
    ),
}


# Slack caps a user group's description but does not publish the limit, so this
# is a conservative guess; the create path falls back to a bare marker if Slack
# refuses it anyway.
_GROUP_DESCRIPTION_MAX = 140


# Ends the description of every group we mint: `[<bridge>:<agent id>]`. The
# agent id ties the group to its agent through a rename on either side; the
# bridge mark (the first eight characters of the bridge's id) keeps clean-up
# away from groups another Switch installation made in the same workspace.
_AGENT_GROUP_TAG = re.compile(r"\[([0-9a-f]{8})?:([0-9A-Za-z-]{36})\]\s*$")


def _group_tag(agent_id: str, bridge_mark: str | None) -> str:
    return f"[{bridge_mark or ''}:{agent_id}]"


def _group_description(agent_description: str, tag: str) -> str:
    """The marker and the tag, with as much of the description between them as
    will fit."""
    blurb = " ".join(agent_description.split())
    room = _GROUP_DESCRIPTION_MAX - len(_AGENT_GROUP_MARKER) - len(tag) - 1
    if len(blurb) > room:
        blurb = blurb[: room - 1].rstrip() + "…" if room > 1 else ""
    if not blurb:
        return f"{_AGENT_GROUP_MARKER}{tag}"
    return f"{_AGENT_GROUP_MARKER}{blurb} {tag}"


@dataclass
class _AgentGroup:
    """One user group in the workspace, as this bridge last saw it.

    `ours` is whether it carries our marker; `agent_id` and `bridge_mark` are
    read from the tag, and are None on a group from before groups carried one.
    """

    group_id: str
    name: str
    handle: str
    description: str
    disabled: bool
    ours: bool
    agent_id: str | None
    bridge_mark: str | None

    @classmethod
    def from_slack(cls, raw: dict[str, Any]) -> _AgentGroup | None:
        group_id = str(raw.get("id", ""))
        if not group_id:
            return None
        description = str(raw.get("description", ""))
        ours = description.startswith(_AGENT_GROUP_MARKER)
        tag = _AGENT_GROUP_TAG.search(description) if ours else None
        return cls(
            group_id=group_id,
            name=str(raw.get("name", "")),
            handle=str(raw.get("handle", "")),
            description=description,
            disabled=bool(raw.get("date_delete")),
            ours=ours,
            agent_id=tag.group(2) if tag else None,
            bridge_mark=tag.group(1) if tag else None,
        )


# Reactions on the message an SDK turn is handling: one for work under way,
# one for a prompt the agent is holding behind something else, and the one
# left for good once a finished turn's status has come down
# (`removes_finished_status`).
_REACTION: dict[ActivityMark, str] = {
    "working": "eyes",
    "queued": "hourglass_flowing_sand",
    "done": "white_check_mark",
    "stopped": "black_square_for_stop",
}


def _granted_scopes(headers: Any) -> frozenset[str] | None:
    """A token's scopes from the `x-oauth-scopes` header Slack sends with a
    Web API answer, or None when it sent none."""
    if not headers:
        return None
    for key, value in dict(headers).items():
        if str(key).lower() == "x-oauth-scopes":
            raw = value[0] if isinstance(value, list) and value else value
            return frozenset(s.strip() for s in str(raw).split(",") if s.strip())
    return None


def _spaceless(text: str) -> str:
    """`text` for matching a name: case folded, with every space dropped."""
    return "".join(text.casefold().split())


def _ts_value(ts: object) -> float:
    """A Slack timestamp as a number, so two compare in time order; none is 0."""
    try:
        return float(str(ts or 0))
    except ValueError:
        return 0.0


def _rate_limit(error: SlackApiError) -> bool:
    """Whether Slack refused for the rate limit, in either shape it uses: the
    name on a Web API error body, or the status where the HTTP layer refused."""
    return (
        error.response.get("error") == "ratelimited"
        or getattr(error.response, "status_code", None) == 429
    )


def _sweep_refusal(error: SlackApiError) -> str | None:
    """Why the group sweep cannot work in a workspace, when Slack's refusal
    says so (`SlackAdapter._sweep_workspace`); None for any other refusal."""
    code = error.response.get("error", "")
    return _USERGROUPS_UNAVAILABLE_ERRORS.get(
        code, _WORKSPACE_OUT_OF_REACH_ERRORS.get(code)
    )


def _retry_after_seconds(error: SlackApiError) -> int:
    """Seconds Slack asked us to wait, falling back to a safe default."""
    headers = getattr(error.response, "headers", None) or {}
    try:
        return max(1, int(headers.get("Retry-After", _RATE_LIMIT_DEFAULT_DELAY)))
    except (TypeError, ValueError):
        return _RATE_LIMIT_DEFAULT_DELAY


class SlackKeptRateLimiting(RuntimeError):
    """Slack answered `ratelimited` to every attempt `SlackAdapter._rate_limited`
    made at a call."""


class SlackStillRateLimited(SlackApiError, PlatformThrottled):
    """Slack answered `ratelimited` to every attempt at a post.

    A `SlackApiError` still, so whatever handles Slack's refusals handles this
    one as before (a later part of a split message is still `MessagePartlySent`);
    a `PlatformThrottled` as well, so a post nothing of which went out is
    posted again later instead of dropped.
    """

    def __init__(self, error: SlackApiError, *, retry_after: float) -> None:
        # Not through `SlackApiError.__init__`, whose `super()` call would
        # reach `PlatformThrottled` without the wait. Its message is the one
        # `error` already carries; its response is set here as it would be.
        PlatformThrottled.__init__(self, str(error), retry_after=retry_after)
        self.response = error.response


class SlackReactionsRateLimited(RuntimeError):
    """Slack is metering reaction calls, so this one was not made.

    Deliberately not `ActivityMarkRefused`, which means refused for the life of
    the turn: this is the case that a later attempt fixes, and the publisher
    tells the two apart by which one it catches.
    """


class SlackUser(BaseModel):
    name: str
    display_name: str


class SlackConnectionConfig(BridgeConnectionConfig):
    bot_token: str
    #: How inbound events reach this bridge, which is decided by which Slack
    #: app the token came from and is not an operator's preference.
    #:
    #: An app the operator registered themselves uses Socket Mode: Switch dials
    #: out and needs no inbound route. The distributed app cannot — Slack does
    #: not permit Socket Mode for it — so its events arrive as signed HTTP
    #: posts to a public endpoint, and there is no app-level token at all.
    #:
    #: Hidden from the registration form because it is not a question an
    #: operator filling that form can be asked: reaching the form at all means
    #: Socket Mode, and the webhook value is written by the install flow.
    event_delivery: SkipJsonSchema[Literal["socket_mode", "webhook"]] = "socket_mode"
    #: Required under Socket Mode and meaningless without it, which the
    #: validator below enforces rather than leaving to be discovered.
    app_token: str | None = Field(
        default=None,
        title="App-level token",
        description=(
            "The xapp-… token with the connections:write scope, from the app's "
            "Basic Information page. Required: it is what opens the connection "
            "Slack delivers events down."
        ),
    )
    workspace_id: str
    # The descriptions are not decoration: both registration forms build
    # themselves from this schema, so what is written here is the only
    # explanation an operator gets next to the checkbox.
    #: An app installed across an Enterprise org has one token for every
    #: workspace an Org Admin added it to, and Slack makes a channel or a user
    #: group in one workspace only, so it has to be told which. With the app
    #: in a single workspace that one is used, and this can stay empty.
    home_workspace_id: str | None = Field(
        default=None,
        title="Home workspace",
        description=(
            "Only for an app installed across a Slack Enterprise org and added "
            "to more than one of its workspaces: the id (T…) of the workspace "
            "Switch makes new channels and agent user groups in. Leave it empty "
            "for an app installed in one workspace."
        ),
    )
    agent_usergroups: bool = Field(
        default=True,
        title="Agent name autocomplete",
        description=(
            "Give each agent a Slack user group so its name completes when you "
            "type @ in a channel. Needs a paid Slack plan and permission for "
            "the bot to manage user groups; without either, agents are still "
            "addressed by typing their name."
        ),
    )

    @model_validator(mode="after")
    def _app_token_matches_delivery(self) -> SlackConnectionConfig:
        """Refuse the two states that would look configured and receive nothing.

        A Socket Mode bridge with no app token opens no connection, so it
        sends fine and never hears a word back — the exact shape of failure
        that reads as "Slack is quiet today" for a week. An app token on a
        webhook bridge is the opposite mistake: a credential for a mechanism
        this bridge does not use, which will be read as evidence that it does.
        """
        if self.event_delivery == "socket_mode" and not self.app_token:
            raise ValueError(
                "app_token is required: without it Switch opens no Socket Mode "
                "connection and this bridge would receive no Slack events at all."
            )
        if self.event_delivery == "webhook" and self.app_token:
            raise ValueError(
                "app_token must be empty for a bridge whose events arrive over "
                "HTTP; the distributed Slack app has no app-level token."
            )
        return self


# Where Slack serves private files from, commercial and GovSlack.
_SLACK_FILE_DOMAINS = ("slack.com", "slack-gov.com")
_SLACK_FILE_DOMAIN_SUFFIXES = (".slack.com", ".slack-gov.com")
_SLACK_FILE_HOST_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*(?:slack\.com|slack-gov\.com)$"
)

# Files of one post whose upload URL and bytes are in flight at once. Slack
# allows files.getUploadURLExternal well over a hundred calls a minute.
_UPLOAD_CONCURRENCY = 8
_UPLOAD_TIMEOUT_SECONDS = 30.0


def _is_slack_file_host(host: str) -> bool:
    """Whether `host` is a valid Slack file domain or subdomain."""
    normalized = host.lower().removesuffix(".")
    return bool(
        _SLACK_FILE_HOST_RE.fullmatch(normalized)
        and (
            normalized in _SLACK_FILE_DOMAINS
            or normalized.endswith(_SLACK_FILE_DOMAIN_SUFFIXES)
        )
    )


def _validate_slack_file_url(url: str) -> None:
    """Refuse any URL whose host is not Slack's own private file service."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"{url!r} is not a Slack file URL") from exc
    host = parts.hostname or ""
    if (
        "\\" in url
        or any(ch.isspace() or ord(ch) < 0x20 for ch in url)
        or parts.scheme != "https"
        or port not in (None, 443)
        or "@" in parts.netloc
        or parts.username
        or parts.password
        or not _is_slack_file_host(host)
    ):
        raise ValueError(f"{url!r} is not a Slack file URL")


# A turn whose end never arrives — the agent died, the session was dropped —
# leaves its stream open with nothing to close it. Far more than this many at
# once is a bridge holding turns nobody is waiting on, so the oldest goes.
_MAX_OPEN_STREAMS = 100

# Slack's own cap on a stream: it closes ten minutes after `chat.startStream`,
# however recently it was appended to, and marks the steps still running as
# failed.
_STREAM_LIFETIME_SECONDS = 600.0

# Far above the open-stream bound on purpose. An entry here is what stops a
# message nothing can change from being asked about again, so evicting one
# resumes that asking for as long as the process lives. Only turns still being
# drawn can reach it — an ended one is stopped by its completion receipt before
# the adapter is consulted — so this is a guard against unbounded growth rather
# than a working limit, and it is set where no plausible number of live turns
# reaches it.
_MAX_WEDGED_MESSAGES = 10_000

# Slack has stopped taking appends for this message and always will have: the
# stream was closed, the reader stopped it, or it belongs to another app. The
# message itself is still there, so the turn is redrawn as an ordinary post.
_STREAM_CLOSED_ERRORS = frozenset(
    {
        "message_not_in_streaming_state",
        "message_not_owned_by_app",
        "stopped_by_user",
        "message_not_found",
    }
)

# Slack is still holding this message open as a stream and refuses an ordinary
# edit until something takes it back or closes it. The open-stream registry
# lives on the adapter and nowhere else, so a restart strands every stream that
# was open at the time: Slack keeps the streaming state and this process no
# longer knows the message was ever a stream. Nothing else would notice — if the
# turn has ended there is no append coming — so the message is refused every
# edit for the rest of its life unless this is answered where it is raised.
_STREAMING_CONFLICT = "streaming_state_conflict"

# What a stream adopted after a restart is told Slack already holds. Empty of
# the turn itself on purpose: every section is then treated as moved and resent,
# which is what repairs the message. The stop control is the one thing that has
# to be remembered, because a stream keeps a block it is no longer sent and a
# turn that ended while this process was away renders no control at all — so
# without this nothing would ever write over the one on screen and the message
# would keep a live-looking button for good. The values are blocks no renderer
# produces, so a turn that *is* still running has its control resent rather than
# mistaken for one already drawn.
#
# Every slot, because which one the control is in depends on how far the turn
# had got when the record was lost, and that is the part nothing here knows. A
# turn only ever gains sections, so the control cannot have been below where the
# redraw now puts it; claiming a slot the message never reached costs a thin
# rule under a finished turn, which is what a retired control leaves anyway.
_STRANDED_BLOCKS: dict[str, dict[str, Any]] = {slot: {} for slot in STREAM_SLOTS}


class _StreamClosed(RichContentFailed):
    """An append refused because Slack has stopped taking appends for good.

    Its own type so that `update_rich` can draw the turn as an ordinary edit
    in the same call, rather than leaving the message as Slack left it until
    the turn next changes. To every other caller it is the `RichContentFailed`
    it inherits from.
    """


class _StreamNotClosed(RichContentFailed):
    """A turn drawn to the end on a stream Slack would not then stop.

    Its own type only so that the stranded-stream recovery can tell it from a
    refused append. Everything the recovery falls back to is about Slack not
    taking an append; by the time this is raised the append has landed and the
    message is right, and running the fallback would spend a second stop call
    on the refusal that just happened and log it as something it was not.

    To every other caller it is the `RichContentFailed` it inherits from: the
    publication did not finish, so the turn is still owed.
    """


@dataclass(frozen=True)
class _Requester:
    """Who asked in a thread, and the workspace they asked from."""

    user_id: str
    team_id: str


@dataclass
class _ActivityStream:
    """An open `chat.startStream` message, and what it has been told so far.

    A stream is a conversation, not a document: Slack keeps the message and
    each append moves part of it. So the adapter has to remember what it last
    said to work out what is worth saying next — resending a section of fifty
    cards that has not changed costs an append and risks nothing useful.

    `blocks` is the last thing written to each section, by `block_id`, so a
    redraw sends only what moved. `opened_at` is when this process opened it,
    on the monotonic clock; None for one taken back after a restart, whose
    opening this process never saw.
    """

    channel_id: str
    ts: str
    opened_at: float | None
    blocks: dict[str, dict[str, Any]] = field(default_factory=dict)


# Slack error codes that mean the credentials themselves are rejected, as
# opposed to Slack refusing a call for some other reason (rate limited, a
# scope not granted, an internal error). `SlackApiError` carries no separate
# type for this — the distinction lives entirely in `response["error"]`.
_SLACK_AUTH_ERROR_CODES = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "account_inactive",
        "token_revoked",
        "token_expired",
    }
)


# A Markdown link's destination: an http(s) or mailto URL with no space or `|`,
# and parentheses only in balanced pairs, as in `Mercury_(planet)`.
_LINK_DESTINATION = r"(?:https?://|mailto:)(?:[^()\s|]|\([^()\s|]*\))+"
# Slack's error codes for a send that sending again will not change: the
# channel is gone or closed to the app, the message itself is refused, the
# app may not post, or the message is not the app's to edit or delete.
# https://api.slack.com/methods/chat.postMessage#errors
_SLACK_REFUSED_FOR_GOOD = _SLACK_AUTH_ERROR_CODES | frozenset(
    {
        "channel_not_found",
        "is_archived",
        "msg_too_long",
        "no_text",
        "invalid_blocks",
        "invalid_blocks_format",
        "invalid_attachments",
        "too_many_attachments",
        "invalid_arguments",
        "restricted_action",
        "restricted_action_read_only_channel",
        "restricted_action_thread_only_channel",
        "restricted_action_non_threadable_channel",
        "cannot_reply_to_message",
        "cant_update_message",
        "cant_delete_message",
        "edit_window_closed",
        "missing_scope",
        "ekm_access_denied",
        "team_access_not_granted",
        "method_deprecated",
        "deprecated_endpoint",
    }
)
# Codes for a refusal that clears by itself or by someone else's hand
# (Slack's own trouble, a rate limit), worth sending again for as long as the
# caller is willing. A code in neither set is worth a few attempts.
_SLACK_REFUSED_FOR_NOW = frozenset(
    {
        "ratelimited",
        "rate_limited",
        "internal_error",
        "fatal_error",
        "service_unavailable",
        "request_timeout",
        "timeout",
    }
)


def _slack_refusal_kind(exc: SlackApiError) -> RefusalKind:
    """How Slack refused a send, read from its error code: see `RefusalKind`.
    A refusal with no readable code (an empty 502, a proxy's error page) or
    an HTTP 429 or 5xx is "transient"."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        return "transient"
    code = _slack_response_field(exc, "error")
    if not isinstance(code, str) or code in _SLACK_REFUSED_FOR_NOW:
        return "transient"
    if code in _SLACK_REFUSED_FOR_GOOD:
        return "permanent"
    return "bounded"


def _slack_refusal_code(exc: BaseException) -> str | None:
    """Slack's error code for a refusal anywhere in `exc`'s chain:
    `RichContentFailed` carries it as its cause."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, SlackApiError):
            code = _slack_response_field(seen, "error")
            return code if isinstance(code, str) else None
        seen = seen.__cause__
    return None


def _slack_failure_reason(exc: SlackApiError) -> FailureReason:
    """`auth_failed` for a rejected token, `platform_error` for everything else
    Slack refuses a call for (rate limits, a missing scope, an outage). Both
    arrive as the same `SlackApiError`, so the code inside the response — not
    the exception's type — is what tells them apart.

    A revoked or rotated bot token is the most common bridge failure in the
    field, and reporting it as `platform_error` would send an operator to
    Slack's status page instead of their own token.
    """
    if _slack_response_field(exc, "error") in _SLACK_AUTH_ERROR_CODES:
        return "auth_failed"
    return "platform_error"


# Slack's error codes for each kind `switch.bridge.errors` counts. A code in
# none of them falls back to the HTTP status Slack answered with.
_SLACK_RATE_LIMIT_CODES = frozenset({"ratelimited", "rate_limited"})
# The token is fine; this channel, or this action, is closed to it. A missing
# scope is here rather than with the credential codes: reinstalling the app
# with the scope fixes it, and every other call the token makes still works.
_SLACK_FORBIDDEN_CODES = frozenset(
    {"not_in_channel", "missing_scope", "restricted_action", "access_denied"}
)
_SLACK_GONE_CODES = frozenset({"channel_not_found", "is_archived"})
# Gone (the bridge unlinks the room) or the app not a member (inviting it fixes it).
_SLACK_SETUP_REFUSALS = _SLACK_GONE_CODES | {"not_in_channel"}
_SLACK_OUTAGE_CODES = frozenset(
    {"internal_error", "fatal_error", "service_unavailable"}
)


def _slack_error_kind(exc: SlackApiError) -> BridgeErrorKind | None:
    """The kind of Slack's refusal, read from its error code and else from
    the status; None when neither says (a bad block)."""
    code = _slack_response_field(exc, "error")
    if code in _SLACK_AUTH_ERROR_CODES:
        return "auth"
    if code in _SLACK_FORBIDDEN_CODES:
        return "forbidden"
    if code in _SLACK_RATE_LIMIT_CODES:
        return "rate_limited"
    if code in _SLACK_GONE_CODES:
        return "not_found"
    if code in _SLACK_OUTAGE_CODES:
        return "platform_error"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return error_kind_for_status(status) if isinstance(status, int) else None


def _slack_response_field(exc: SlackApiError, key: str) -> Any:
    """`key` from the body of Slack's refusal, or None when it has no such
    field or no readable body."""
    # `.response` is not always a mapping. On the async client slack_sdk
    # raises `SlackApiError(message, res)` with the raw `aiohttp.ClientResponse`
    # whenever the body it was handed is not the JSON the content type claimed
    # — an empty 502, a proxy's error page. That object has no `.get`, and this
    # is evaluated inside the argument list of the `emit_safely` that reports
    # the failure, so an `AttributeError` here would replace the bridge's real
    # exception with a meaningless one *and* suppress the event. Nor does a
    # `.get` promise a mapping: `AsyncSlackResponse.get` itself raises when
    # the body it holds is text, as a proxy's plain-text 5xx is.
    response = getattr(exc, "response", None)
    reader = getattr(response, "get", None)
    try:
        return reader(key) if callable(reader) else None
    except Exception:
        return None


def _slack_failure(exc: BaseException) -> str:
    """A failed Slack call in a few words: Slack's error code, or what went
    wrong reaching it."""
    if isinstance(exc, SlackApiError):
        return str(_slack_response_field(exc, "error") or exc)
    return str(exc) or type(exc).__name__


async def _org_team_ids(client: AsyncWebClient) -> tuple[str, ...]:
    """The workspaces an org-wide install was added to, by id.

    Only an Org Admin adds the app to a workspace, and until one does the
    install reaches none: Slack's `auth.teams.list` answers for an org token
    and is the one place that says which.
    """
    ids: list[str] = []
    cursor: str | None = None
    while True:
        page = await client.auth_teams_list(limit=_ORG_TEAMS_PAGE, cursor=cursor)
        ids.extend(
            str(team["id"]) for team in page.get("teams") or [] if team.get("id")
        )
        cursor = (page.get("response_metadata") or {}).get("next_cursor") or None
        if cursor is None:
            return tuple(dict.fromkeys(ids))


def _channel_creation_refused(
    exc: SlackApiError, channel_name: str, *, named_by_caller: bool
) -> BridgeOperationError | ValueError:
    """What to raise for a `conversations.create` that Slack refused and a
    fresh name will not fix: Slack's error code, and what would fix it.

    A name Slack rejects is the caller's to fix only when `named_by_caller`
    (a room's own name); a name Switch derived is reported as Slack's refusal.
    """
    code = _slack_response_field(exc, "error") or str(exc)
    prefix = f"Slack would not create channel #{channel_name} ({code})"
    if named_by_caller and isinstance(code, str) and code.startswith("invalid_name"):
        return ValueError(
            f"{prefix}: Slack does not accept that as a channel name. Use a room "
            "name with lowercase letters, digits, hyphens or underscores."
        )
    if code == "missing_scope":
        needed = _slack_response_field(exc, "needed")
        scope = f"the {needed} scope" if needed else "a scope it needs"
        return BridgeOperationError(
            f"{prefix}: the Switch Slack app lacks {scope}. Add it to the app's "
            "bot token scopes and reinstall the app in the workspace."
        )
    if code in _SLACK_AUTH_ERROR_CODES:
        return BridgeOperationError(
            f"{prefix}: Slack no longer accepts the bridge's token. Reconnect "
            "the Slack bridge (reinstall the app, or update its bot token)."
        )
    if code == "restricted_action":
        return BridgeOperationError(
            f"{prefix}: this workspace does not let the Switch app create "
            "channels. A Slack admin can allow it under the workspace's "
            "channel management settings, or bind the room to an existing "
            "channel instead."
        )
    if code == "not_allowed_token_type":
        return BridgeOperationError(
            f"{prefix}: the bridge is configured with a token Slack does not "
            "accept for this. Configure it with the app's bot token (xoxb-)."
        )
    if code == "ratelimited":
        return BridgeOperationError(
            f"{prefix}: Slack is rate limiting channel creation. Try again in "
            f"{_retry_after_seconds(exc)} seconds."
        )
    return BridgeOperationError(f"{prefix}.")


# Where Slack sends a slash command's answers, on its commercial and its
# government cloud. Nothing else is posted to.
_RESPONSE_URL_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com"})
# What `chat.postMessage` answers in a channel the app has not been added to.
_APP_NOT_IN_CHANNEL_CODES = frozenset({"not_in_channel", "channel_not_found"})


def _prompt_button(prompt: DirectPrompt, position: int, label: str) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button",
        "action_id": position_action(position),
        "value": prompt.token,
        "text": {"type": "plain_text", "text": label},
    }
    if position == len(prompt.labels):
        button["style"] = "danger"
    return button


#: What the official Switch app's slash commands start with: `/switch-reset`
#: for `!reset`. Every app in a Slack workspace shares one slash namespace, so
#: an app installed into other people's workspaces cannot take `/help` or
#: `/reset` (Slack's Marketplace asks for this too). An app a workspace made
#: for itself keeps the bare names it was made with. Both forms are accepted
#: from any app.
OFFICIAL_COMMAND_PREFIX = "switch-"


def slash_command(name: str, connection_config: Mapping[str, object]) -> str:
    """How `!name` is written as a slash command on this connection's app.

    Only the official app delivers events by webhook (Slack does not let a
    distributed app use Socket Mode), which is what tells it apart.
    """
    if connection_config.get("event_delivery", "socket_mode") == "webhook":
        return f"/{OFFICIAL_COMMAND_PREFIX}{name}"
    return f"/{name}"


def in_room_command(slash: str) -> str:
    """The in-room command a slash command names: `/switch-reset` and
    `/reset` are both `reset`."""
    name = slash.lstrip("/")
    return name.removeprefix(OFFICIAL_COMMAND_PREFIX)


def could_not_process(connection_config: Mapping[str, object]) -> str:
    """Said, to the person alone, when a button press or a slash command
    reached this app but could not be acted on. It says nothing of why: what
    went wrong is in the server's log, and a reason shown here could carry
    what it must not."""
    return (
        "Switch couldn't process that. Try again in a moment. If you were "
        f"linking your account, type `{slash_command('link-account', connection_config)}` "
        "with the code Switch Console shows you."
    )


# The modal an agent's owner answers its secret request in. Slack caps a
# plain-text input at 3000 characters; a longer value is given in Console.
SECRET_FORM_CALLBACK = "switch.secret_answer"
SECRET_VALUE_MAX = 3000


def secret_form_view(
    form: SecretForm, channel_id: str, thread_ref: str | None
) -> dict[str, Any]:
    """`form` as a Slack modal. Where to reply is carried in
    `private_metadata`, which Slack hands back with the submission."""
    return {
        "type": "modal",
        "callback_id": SECRET_FORM_CALLBACK,
        "title": {"type": "plain_text", "text": "Give a secret"},
        "submit": {"type": "plain_text", "text": "Give"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "private_metadata": json.dumps(
            {
                "request_id": form.request_id,
                "channel_id": channel_id,
                "thread_ref": thread_ref,
            }
        ),
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*{escape_mrkdwn(form.agent_name)}* asks for `{form.name}`:",
                },
            },
            {
                "type": "section",
                "text": {"type": "plain_text", "text": form.purpose, "emoji": False},
            },
            {
                "type": "input",
                "block_id": "value",
                "label": {"type": "plain_text", "text": "Value"},
                "hint": {
                    "type": "plain_text",
                    "text": f"Up to {SECRET_VALUE_MAX} characters. Give a longer one in Switch Console.",
                },
                "element": {
                    "type": "plain_text_input",
                    "action_id": "value",
                    "multiline": True,
                    "max_length": SECRET_VALUE_MAX,
                },
            },
        ],
    }


# The ids Slack gives an app's bot, under which an app's posts with no user are
# bridged. A person's id starts with U or W, but so does a bot user's.
_SLACK_BOT_ID = re.compile(r"^B[A-Z0-9]+$")
_SLACK_BOT_ACCOUNT = "This is a Slack app's or bot's account, which isn't one person's."


class SlackAdapter(PlatformAdapter):
    display_name: ClassVar[str] = "Slack"
    # Slack apps cannot delete a channel outside Enterprise Grid's admin API.
    channel_on_delete = "archived"
    docs_slug: ClassVar[str | None] = "slack"
    # A quiet Slack bridge opens no Socket Mode connection. One over the
    # Events API opens none anywhere: Slack posts each event to one process.
    keeps_quiet_unless_listening: ClassVar[bool] = True
    direct_chats_are_buddy_chats: ClassVar[bool] = True
    # Agents' user groups are made and kept in line by the process holding
    # the bridge; a quiet copy only reads them (`learn_agent_identities`).
    provisions_identities_when_quiet: ClassVar[bool] = False
    # Slack sends an event nobody acknowledged again, a minute later.
    sends_missed_events_again: ClassVar[bool] = True
    # Slack routes events to a new Socket Mode connection about a second
    # after it opens; a post in that second would otherwise come a minute late.
    listening_settles_seconds: ClassVar[float] = 5.0
    checks_channel_membership: ClassVar[bool] = True

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        if isinstance(exc, SlackApiError):
            return _slack_failure_reason(exc)
        return None

    @classmethod
    def classify_error(cls, exc: BaseException) -> BridgeErrorKind | None:
        if isinstance(exc, SlackApiError):
            return _slack_error_kind(exc)
        return None

    @classmethod
    def classify_refusal(cls, exc: BaseException) -> RefusalKind:
        """Read Slack's refusal out of the chain: `RichContentFailed` carries
        it as its cause. A throttle is "transient"; a `SlackApiError` is
        judged by its code (`_slack_refusal_kind`); anything else, such as a
        dropped connection, is "transient"."""
        seen: BaseException | None = exc
        while seen is not None:
            if isinstance(seen, RichContentThrottled):
                return "transient"
            if isinstance(seen, SlackApiError):
                return _slack_refusal_kind(seen)
            seen = seen.__cause__
        return "transient"

    @classmethod
    def refused_as_gone(cls, exc: BaseException) -> bool:
        """`channel_not_found` is also what a private channel the app was
        removed from answers, which is gone for the app all the same;
        `confirm_gone` asks again before the room is unlinked."""
        return _slack_refusal_code(exc) in _SLACK_GONE_CODES

    @classmethod
    def gone_for_certain(cls, exc: BaseException) -> bool:
        """`is_archived` is only ever an archived channel; `channel_not_found`
        is also a private channel nobody has added the app to yet."""
        return _slack_refusal_code(exc) == "is_archived"

    async def confirm_gone(self, channel_id: str, exc: BaseException) -> bool:
        if _slack_refusal_code(exc) == "is_archived":
            return True
        client = self._web_client
        if client is None:
            return False
        try:
            result = await client.conversations_info(channel=channel_id)
        except SlackApiError as error:
            return _slack_response_field(error, "error") in _SLACK_GONE_CODES
        except Exception:
            logger.warning(
                "Could not ask Slack again whether channel %s is gone",
                channel_id,
                exc_info=True,
            )
            return False
        channel = result.get("channel")
        return isinstance(channel, dict) and bool(channel.get("is_archived"))

    draws_session_activity: ClassVar[bool] = True
    draws_status_on_posts: ClassVar[bool] = True
    separate_attention_slot: ClassVar[bool] = True
    #: `reply_broadcast`: the same message in the thread and in the channel,
    #: so a card threaded under a channel-root message is still seen there.
    broadcasts_thread_replies: ClassVar[bool] = True
    channel_mention: ClassVar[str | None] = "<!channel>"
    #: `chat.postEphemeral`: in the channel, to one member alone.
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "ephemeral"

    #: Cheap on a stream in a way it never was on an edit. An append is rate
    #: limited at 100+/min and redraws nothing, so the clock ticks in the one
    #: message without disturbing what is open in front of a reader.
    redraws_for_elapsed_time: ClassVar[bool] = True
    supports_activity_reactions: ClassVar[bool] = True
    supports_queue_reaction: ClassVar[bool] = True
    recovers_uncertain_posts: ClassVar[bool] = True

    #: `chat.delete` takes back a card posted under an agent's own name and
    #: icon. Slack restricts deleting an *impersonated* message, which is a
    #: message sent as a real member; `chat:write.customize` is not that, and
    #: the typing indicator has always been posted and deleted this way.
    removes_answered_cards: ClassVar[bool] = True

    #: A turn's activity is a message of its own in the thread, and Slack's
    #: Activity and Threads views list every one of them. Once the reply is
    #: there, "Worked for 12s. 2 tool calls." is only in the way, so it is
    #: deleted and the asking message keeps a checkmark instead. A turn that
    #: failed or was stopped keeps its message: it says what did not happen.
    removes_finished_status: ClassVar[bool] = True
    keeps_stopped_status: ClassVar[bool] = True

    #: Every publication carries its token in `block_id` and in the message's
    #: metadata, so a status is as findable as a card despite printing no
    #: handle of its own.
    carries_publication_marker: ClassVar[bool] = True

    #: Slack writes a `switchdash://` link as `<switchdash://…|label>`, which
    #: its clients do not open, so it needs the https redirect too.
    renders_custom_url_schemes: ClassVar[bool] = False

    # Every Slack bridge in this process shares one, because resolving a
    # mention that crossed a workspace boundary means reading a group another
    # bridge minted; the directory keeps each tenant's apart. Rebind it to a
    # fresh instance to isolate a test.
    agent_group_directory: ClassVar[SlackAgentGroupDirectory] = (
        SlackAgentGroupDirectory()
    )

    @classmethod
    def claimed_workspace(cls, connection_config: dict[str, object]) -> str | None:
        return f"Slack workspace {connection_config['workspace_id']}"

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        """Check the bot token works and belongs to the configured workspace.

        `workspace_id` is what a workspace is claimed by, so it has to be the
        token's workspace and not merely a value someone typed. On an
        Enterprise Grid org it may name the org rather than the workspace.
        """
        config = SlackConnectionConfig.model_validate(connection_config)
        try:
            auth = await AsyncWebClient(
                **slack_client_kwargs(config.bot_token)
            ).auth_test()
        except SlackApiError as exc:
            raise BridgeCredentialError(
                f"Slack refused the bot token: {exc.response.get('error', exc)}"
            ) from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise BridgeCredentialError(
                f"Could not reach Slack to check the bot token: "
                f"{exc or type(exc).__name__}. Try again."
            ) from exc
        authenticated = {
            str(auth.get("team_id") or ""),
            str(auth.get("enterprise_id") or ""),
        } - {""}
        if config.workspace_id not in authenticated:
            raise BridgeCredentialError(
                f"The bot token belongs to Slack workspace "
                f"{auth.get('team_id')}, not {config.workspace_id}. Set "
                "workspace_id to the workspace the app is installed in."
            )
        home = config.home_workspace_id
        if not home:
            return
        if not auth.get("is_enterprise_install"):
            if home != auth.get("team_id"):
                raise BridgeCredentialError(
                    f"Home workspace is only for an app installed across a "
                    f"Slack Enterprise org. This app is installed in workspace "
                    f"{auth.get('team_id')} alone, so leave Home workspace empty."
                )
            return
        try:
            teams = await _org_team_ids(AsyncWebClient(token=config.bot_token))
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as exc:
            raise BridgeCredentialError(
                "Could not ask Slack which workspaces the app was added to, to "
                f"check Home workspace: {_slack_failure(exc)}. Try again."
            ) from exc
        if home not in teams:
            added = ", ".join(teams) if teams else "none yet"
            raise BridgeCredentialError(
                f"Home workspace {home} is not one of the workspaces this app "
                f"was added to in the org ({added}). An Org Admin adds it to a "
                "workspace in Slack's admin settings, or pick one of those."
            )

    def __init__(self, *, config: SlackConnectionConfig) -> None:
        super().__init__()
        self._config = config
        self._web_client: AsyncWebClient | None = None
        # Sends a file's bytes to the URL Slack issued for it.
        self._upload_http: Callable[[], httpx.AsyncClient] = lambda: httpx.AsyncClient(
            timeout=_UPLOAD_TIMEOUT_SECONDS
        )
        self._socket_client: SocketModeClient | None = None
        # Set once the Socket Mode connection is open, from when posts reach
        # this adapter live (`listening`).
        self._socket_connected = False
        self._bot_user_id: str = ""
        self._bot_id: str = ""
        self._team_id: str = ""
        # The Enterprise org the token belongs to, when it belongs to one, and
        # whether it was installed across that org rather than in one of its
        # workspaces. An org-wide token reaches every workspace an Org Admin
        # added the app to (`_org_team_ids`), and Slack asks it to name one
        # for the calls that act in a workspace (`_home_team`).
        self._enterprise_id: str = ""
        self._org_install = False
        self._org_team_ids: tuple[str, ...] = ()
        self._org_teams_read_at: float | None = None
        # The workspace an org-wide install keeps agent user groups in, found
        # when they are first loaded; None from any other token, which has
        # one workspace and is not asked to name it.
        self._group_team_id: str | None = None
        # The bot token's scopes as Slack listed them when the adapter
        # started, or None when Slack did not say.
        self._granted_scopes: frozenset[str] | None = None
        self._tenant_id: str | None = None
        self._user_cache: dict[str, SlackUser] = {}
        # Each person's workspace as Slack last described them, for a message
        # that does not say which one it came from (one read back after a
        # reconnect carries no `user_team`): an org-wide install's stream has
        # to name it (`_stream_team`).
        self._user_teams: dict[str, str] = {}
        # Whether each Slack user seen in a channel's member list is a bot (an
        # app's bot user, Slackbot) or a deactivated account, so lining a room
        # up with its channel asks Slack once per person, not on every pass.
        self._not_a_person: dict[str, bool] = {}
        self._channel_name_cache: dict[str, str] = {}
        self._seen_ts: OrderedDict[str, None] = OrderedDict()
        self._seen_ts_max = 1000
        self._channel_type_cache: dict[str, str] = {}
        self._last_user_message_ts: dict[str, str] = {}
        # The message a card button was pressed on, by message ref, as each
        # press in flight carried it, held while the press is handled.
        self._pressed_cards: dict[str, list[dict[str, Any]]] = {}
        # Thread root (thread_ts, else message ts) of the last inbound user
        # message per channel — used to thread the "thinking" indicator into the
        # conversation the agent is responding to.
        self._last_thread_ts: dict[str, str] = {}
        # Who last spoke in a thread, by (channel, thread root). A stream has
        # to name the person it is being streamed to, and the person who asked
        # is the one waiting on the answer. A thread nobody has touched in the
        # last few hundred is one no turn is about to be published into.
        # With the workspace they wrote from, which an org-wide install's
        # stream has to name and has no single one of its own to fall back on.
        self._thread_requester: OrderedDict[tuple[str, str], _Requester] = OrderedDict()
        self._thread_requester_max = 500
        # Open activity streams by message ref, holding what has already been
        # appended so a redraw can send only what changed.
        self._streams: OrderedDict[str, _ActivityStream] = OrderedDict()
        # Messages a finished stream drew in more than one section, which
        # nothing can redraw. The value records whether that has already been
        # reported, so a turn asked for repeatedly says it once. Bounded and
        # in-memory, so a restart or enough later turns lose the protection and
        # a publication after that collapses the message. See `_settle_stream`.
        self._unredrawable: OrderedDict[str, bool] = OrderedDict()
        # Agent posts as Slack holds them before a turn's status was drawn on
        # them (`show_status_on_post`), so taking it off restores them. None
        # for a post that is a status alone (`post_status`).
        self._posts_before_status: OrderedDict[
            str, tuple[str, list[dict[str, Any]]] | None
        ] = OrderedDict()
        # Folded Slack username → user id, for resolving outbound @mentions to
        # real Slack mentions. Primed from the bridge's known external users and
        # topped up as new ones are resolved.
        self._username_to_id: dict[str, str] = {}
        self._thinking_ts: dict[tuple[str, str], str] = {}
        # Agent user groups, when enabled. Slack owns these objects, so they are
        # read back from Slack rather than stored alongside the agent; each of
        # ours carries its agent's id, which is what ties it to the agent.
        # Every group in the workspace, by id, as last seen.
        self._groups: dict[str, _AgentGroup] = {}
        # Folded agent name → subteam id, and subteam id → agent name.
        self._agent_group_ids: dict[str, str] = {}
        self._agent_group_names: dict[str, str] = {}
        # Agent id → subteam id.
        self._agent_group_by_agent: dict[str, str] = {}
        # The agents this bridge has been told about, by id: what each group
        # should look like, so a change made in Slack can be put back.
        self._known_agents: dict[str, AgentIdentity] = {}
        # Every group in the workspace, id → handle, so a mention of one we do
        # not own still renders as a handle instead of raw markup.
        self._group_handles: dict[str, str] = {}
        self._agent_groups_loaded = False
        self._bridge_id: str | None = None
        # Set by the lifecycle (`set_tenant_bridges_reader`).
        self._read_tenant_bridges: Callable[[], Awaitable[frozenset[str]]] | None = None
        # The group sweep loop (`_run_group_sweeps`): `_group_sweep_wanted`
        # asks it for a pass, and `_group_sweep_idle` is set while it waits for
        # the next.
        self._group_sweep: asyncio.Task[None] | None = None
        self._group_sweep_requested = False
        self._group_sweeps_stopped = False
        self._group_sweep_wanted = asyncio.Event()
        self._group_sweep_idle = asyncio.Event()
        # Per workspace, the last pass's untraced count, and per workspace and
        # step ("look for", "switch off") Slack's refusal, so each is logged
        # loudly only when it changes.
        self._untraced_groups: dict[str | None, int] = {}
        self._sweep_refusals: dict[tuple[str | None, str], str] = {}
        # Set to Slack's error code once the workspace has told us it cannot
        # host user groups, so the bridge stops asking and says so only once.
        self._agent_usergroups_off_reason: str | None = None
        # (channel_id, ts, mark) currently carrying that reaction.
        self._marked: set[tuple[str, str, ActivityMark]] = set()
        # (channel_id, ts) Slack says it cannot find. Retrying it on every
        # progress report of a long turn is how one unmarkable message became
        # a warning a second for as long as the agent worked.
        self._unmarkable: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._unmarkable_max = 500
        # The publisher redraws every few seconds and keeps asking until a mark
        # lands, so without these the retries hold the limit open.
        self._reactions_cooldown = Cooldown(
            "Slack",
            "reactions",
            "workspace",
            "Marks on messages stop changing until then.",
        )
        self._rich_update_cooldown = Cooldown(
            "Slack",
            "message updates",
            "workspace",
            "Every card the bridge draws is frozen until then.",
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
        # Single-bot identity model: agents share one Slack bot via per-message
        # username/icon override, so there is no per-agent join to detect. The
        # app's own join to a channel is surfaced via on_app_joined instead.
        self._on_agent_joined = on_agent_joined
        self._on_user_joined = on_user_joined
        self._on_app_joined = on_app_joined

        self._web_client = AsyncWebClient(**slack_client_kwargs(self._config.bot_token))

        auth = await self._web_client.auth_test()
        if not auth.get("ok"):
            raise RuntimeError(
                f"Slack auth_test failed: {auth.get('error', 'unknown error')}"
            )
        self._bot_user_id = auth["user_id"]
        self._bot_id = str(auth.get("bot_id", ""))
        # The team this bot is installed in. Not the same as the configured
        # workspace id on an Enterprise Grid org. Agent group lookup uses
        # the authenticated team identity rather than the configured org.
        self._team_id = str(auth.get("team_id", ""))
        self._enterprise_id = str(auth.get("enterprise_id") or "")
        self._org_install = bool(auth.get("is_enterprise_install"))
        self._granted_scopes = _granted_scopes(auth.headers)
        logger.info(
            "Slack adapter authenticated as %s (workspace %s)",
            auth.get("user", ""),
            auth.get("team", ""),
        )
        if self._org_install:
            await self._read_org_teams(at_start=True)

        if self._config.event_delivery == "webhook":
            # Nothing to connect: events are posted to the public endpoint,
            # which verifies them and calls dispatch_event below. Said out loud
            # because a bridge that opens no connection and logs nothing is
            # indistinguishable from one that failed to.
            logger.info(
                "Slack adapter listening over HTTP; events arrive at the "
                "messaging install endpoint rather than over Socket Mode"
            )
        elif not self._listening:
            # Another switch-core process holds the bridge and keeps its
            # Socket Mode connection. This one only calls the Web API.
            logger.info(
                "Slack adapter running quietly: another process holds this "
                "bridge's Socket Mode connection"
            )
        else:
            # Narrowing for the type checker; the config validator is what
            # actually guarantees it.
            assert self._config.app_token is not None
            self._socket_client = SocketModeClient(
                app_token=self._config.app_token,
                web_client=self._web_client,
            )
            self._socket_client.socket_mode_request_listeners.append(
                self._handle_socket_event  # type: ignore[arg-type]
            )
            await self._socket_client.connect()
            self._socket_connected = True
            logger.info("Slack Socket Mode connected")

    def set_tenant_id(self, tenant_id: str) -> None:
        self._tenant_id = tenant_id

    def _directory_tenant(self) -> str:
        if self._tenant_id is None:
            raise RuntimeError(
                "Slack adapter used the shared agent group directory before "
                "set_tenant_id() was called"
            )
        return self._tenant_id

    # ── Installed across an Enterprise org ───────────────────────────────────

    def channel_scope(self) -> frozenset[str]:
        """The workspace, and the Enterprise org when there is one.

        A channel id is unique across a whole Enterprise org, so any two
        connections in one org see a channel under the same id: two apps in
        the org, or an app installed across it and one installed in a
        workspace of it. An org-wide install also names every workspace it
        was added to, which is what a connection elsewhere in the org saved
        as its `workspace_id` when it was set up with a workspace's id.
        """
        return frozenset({self._team_id, self._enterprise_id, *self._org_team_ids}) - {
            ""
        }

    @classmethod
    def configured_channel_scope(
        cls, connection_config: Mapping[str, object]
    ) -> frozenset[str]:
        """The `workspace_id` it was saved with, which the credential check
        made the token's workspace or its Enterprise org."""
        workspace_id = connection_config.get("workspace_id")
        return (
            frozenset({workspace_id}) if isinstance(workspace_id, str) else frozenset()
        )

    async def _read_org_teams(self, *, at_start: bool) -> tuple[str, ...]:
        """Ask Slack which workspaces this org-wide install was added to.

        A failure keeps what was known, says so, and is asked again on the
        next use: the bridge still sends to every channel it is in, and what
        needs the list (finding people, making a channel) waits for it rather
        than guessing.
        """
        client = self._require_web_client()
        try:
            teams = await _org_team_ids(client)
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as exc:
            logger.warning(
                "Could not ask Slack which workspaces the app installed across "
                "Enterprise org %s was added to (%s); finding people and making "
                "channels wait until it answers",
                self._enterprise_id,
                _slack_failure(exc),
            )
            return self._org_team_ids
        if at_start or teams != self._org_team_ids:
            logger.info(
                "Slack app is installed across Enterprise org %s and added to "
                "%d of its workspaces: %s",
                self._enterprise_id,
                len(teams),
                ", ".join(teams) or "none yet",
            )
        self._org_team_ids = teams
        self._org_teams_read_at = time.monotonic()
        return teams

    async def _org_teams(self) -> tuple[str, ...]:
        """The workspaces the org-wide install reaches, asked again once the
        last answer is `_ORG_TEAMS_MAX_AGE_SECONDS` old."""
        read_at = self._org_teams_read_at
        if read_at is None or time.monotonic() - read_at > _ORG_TEAMS_MAX_AGE_SECONDS:
            return await self._read_org_teams(at_start=False)
        return self._org_team_ids

    async def _home_team(self, what: str) -> str:
        """The workspace an org-wide install makes channels and user groups
        in: Home workspace when it is set, the one workspace when the app was
        added to only one. Raises `BridgeOperationError` saying what to do
        when there is no such answer, `what` saying what could not be done.
        """
        wanted = self._config.home_workspace_id
        teams = await self._org_teams()
        if self._org_teams_read_at is None:
            if wanted:
                return wanted
            raise BridgeOperationError(
                f"Switch couldn't {what}: Slack did not say which workspaces of "
                "the Enterprise org the app was added to. Try again shortly."
            )
        if wanted:
            if wanted not in teams:
                raise BridgeOperationError(
                    f"Switch couldn't {what}: Home workspace {wanted} is not one "
                    "of the workspaces the Slack app was added to "
                    f"({', '.join(teams) or 'none yet'}). An Org Admin adds the "
                    "app to a workspace in Slack's admin settings, or set Home "
                    "workspace to one it is in."
                )
            return wanted
        if len(teams) == 1:
            return teams[0]
        if not teams:
            raise BridgeOperationError(
                f"Switch couldn't {what}: the Slack app is installed across the "
                "Enterprise org but not added to any of its workspaces yet. An "
                "Org Admin adds it to them in Slack's admin settings."
            )
        raise BridgeOperationError(
            f"Switch couldn't {what}: the Slack app is added to {len(teams)} "
            "workspaces of the Enterprise org, and Slack has to be told which "
            "one. Set Home workspace on the messaging app to one of "
            f"{', '.join(teams)}."
        )

    def _group_workspace(self) -> str:
        """The workspace this bridge's agent groups are published under in
        `agent_group_directory`: where an org-wide install keeps them, or the
        token's own workspace."""
        return self._group_team_id or self._team_id

    async def _team_argument(self, what: str) -> str | None:
        """`team_id` for a call that acts in one workspace: the home workspace
        from an org-wide token, which Slack requires, and None from any
        other, which leaves it out (slack_sdk drops arguments that are None).
        """
        if not self._org_install:
            return None
        return await self._home_team(what)

    async def _listing_teams(self) -> list[str | None]:
        """The workspaces to list people in: each one an org-wide install was
        added to, or None for the token's own. `users.list` needs a workspace
        from an org-wide token and lists only that one's members."""
        if not self._org_install:
            return [None]
        teams = await self._org_teams()
        if self._org_teams_read_at is None:
            raise RuntimeError(
                "Slack did not say which workspaces of the Enterprise org the "
                "app was added to, so its people cannot be listed yet"
            )
        return list(teams)

    async def stop(self) -> None:
        self._socket_connected = False
        self._group_sweeps_stopped = True
        sweep, self._group_sweep = self._group_sweep, None
        if sweep is not None and not sweep.done():
            sweep.cancel()
            await asyncio.wait([sweep])
        if self._socket_client:
            try:
                await self._socket_client.close()
            except Exception:
                pass
            self._socket_client = None
        self._web_client = None
        if self._tenant_id is not None:
            self.agent_group_directory.forget(self._tenant_id, self._group_workspace())
        logger.info("Slack adapter stopped")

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
        if not self._web_client:
            raise BridgeOperationError(
                "Cannot send a message: the Slack client is not connected"
            )

        agent = await self.agent_rendering(sender_name)
        return await self._post_parts(
            channel_id,
            content,
            {
                "username": agent.field_label,
                "icon_url": slack_icon_argument(agent.icon_url, sender_name),
                "thread_ts": self._reply_thread_ts(
                    channel_id, thread_root_id, room_wide_mention
                ),
                "unfurl_links": False,
                "unfurl_media": False,
            },
        )

    async def _post_parts(
        self, channel_id: str, text: str, arguments: dict[str, Any]
    ) -> str | None:
        """Post `text` as however many messages Slack's length limit needs.

        `arguments` is the rest of every part's `chat.postMessage`: who it is
        posted as and the thread it goes in. Returns the FIRST part's ref, the
        one the bridge maps the room event to. When Slack takes no part at all,
        its `SlackApiError` is logged and raised, as `post_blocks` does, so the
        caller can tell an archived channel from an outage.

        A refused later part ends the run, as on every platform that splits:
        the channel is told how much of the message it has, and
        `MessagePartlySent` is raised so the parts already posted are not
        posted again.
        """
        pending = split_markdown(text, _MESSAGE_TEXT_MAX)
        first_ref: str | None = None
        delivered = 0
        while pending:
            part = pending.pop(0)
            try:
                ts = await self._post_part(channel_id, part, arguments)
            except SlackApiError as error:
                refusal = error.response.get("error")
                if refusal == "msg_too_long" and len(part) > _MESSAGE_TEXT_RECOMMENDED:
                    pending[:0] = split_markdown(part, _MESSAGE_TEXT_RECOMMENDED)
                    continue
                if first_ref is None:
                    # The channel's setup, not a failure of Switch's.
                    logger.log(
                        logging.WARNING
                        if refusal in _SLACK_SETUP_REFUSALS
                        else logging.ERROR,
                        "Slack refused a message for channel %s (%s), so none of "
                        "it was posted",
                        channel_id,
                        refusal or error,
                    )
                    raise
                total = delivered + 1 + len(pending)
                await self._say_partly_sent(
                    channel_id, arguments, delivered, total, refusal or str(error)
                )
                raise MessagePartlySent(
                    platform="Slack",
                    first_ref=first_ref,
                    delivered=delivered,
                    total=total,
                ) from error
            if first_ref is None:
                if not ts:
                    raise RuntimeError(
                        f"Slack accepted a message in channel {channel_id} "
                        "without returning its message reference."
                    )
                first_ref = f"{channel_id}:{ts}"
            delivered += 1
        return first_ref

    async def _post_part(
        self, channel_id: str, text: str, arguments: dict[str, Any]
    ) -> str:
        """One `chat.postMessage`, waiting out a rate limit; its `ts`."""
        client = self._require_web_client()
        result = await self._waiting_out_rate_limits(
            lambda: client.chat_postMessage(channel=channel_id, text=text, **arguments),
            what=f"post to channel {channel_id}",
        )
        return str(result.get("ts", ""))

    async def _say_partly_sent(
        self,
        channel_id: str,
        arguments: dict[str, Any],
        delivered: int,
        total: int,
        refusal: str,
    ) -> None:
        logger.error(
            "Only %d of %d parts of a message reached Slack channel %s: %s",
            delivered,
            total,
            channel_id,
            refusal,
        )
        notice = (
            f"_Only {delivered} of {total} parts of this message could be "
            "delivered; Slack refused the rest._"
        )
        try:
            await self._post_part(channel_id, notice, arguments)
        except SlackApiError as error:
            logger.error(
                "Could not tell Slack channel %s that a message is missing its "
                "last %d parts; nothing there says it is cut short: %s",
                channel_id,
                total - delivered,
                error,
            )

    async def _waiting_out_rate_limits(
        self, call: Callable[[], Awaitable[Any]], *, what: str
    ) -> Any:
        """Make one Slack call that posts, waiting out a rate limit rather
        than losing what it posts.

        Slack names the wait in `Retry-After`. After `_SEND_ATTEMPTS` the last
        refusal is raised as `SlackStillRateLimited`, still a `SlackApiError`,
        so a caller handles a workspace that stays throttled the way it
        handles every refusal, and the relay can post it again later."""
        for attempt in range(1, _SEND_ATTEMPTS + 1):
            try:
                return await call()
            except SlackApiError as error:
                if not _rate_limit(error):
                    raise
                if attempt == _SEND_ATTEMPTS:
                    raise SlackStillRateLimited(
                        error, retry_after=self._retry_after(error)
                    ) from error
                delay = self._retry_after(error)
                logger.warning(
                    "Slack rate-limited the attempt to %s; trying again in %.0fs "
                    "(attempt %d of %d)",
                    what,
                    delay,
                    attempt,
                    _SEND_ATTEMPTS,
                )
                await asyncio.sleep(delay)
        raise AssertionError(f"Unreachable: no attempt was made to {what}")

    def _reply_thread_ts(
        self, channel_id: str, thread_root_id: str | None, room_wide_mention: bool
    ) -> str | None:
        # An explicit thread root (a bridged reply) wins; otherwise DM "lobby"
        # channels keep their auto-threading under the last user message.
        if thread_root_id:
            return (
                self._parse_message_ref(thread_root_id)[1]
                if ":" in thread_root_id
                else thread_root_id
            )
        if (
            self._channel_type_cache.get(channel_id) in ("im", "mpim")
            and not room_wide_mention
        ):
            # Not for a room-wide mention: Slack sends no channel-wide alert
            # from a thread.
            return self._last_user_message_ts.get(channel_id)
        return None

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
        """The card as Block Kit, with `fallback_text` as the message text a
        notification and a client that cannot draw blocks show. A card Slack
        rejects as malformed is posted as that text (`post_blocks`)."""
        return await self.post_blocks(
            channel_id,
            sender_name,
            fallback_text,
            ui_spec_to_blocks(spec, self._card_mrkdwn),
            self._reply_thread_ts(channel_id, thread_root_id, room_wide_mention),
            reply_broadcast=False,
        )

    def _card_mrkdwn(self, text: str) -> str:
        """Card text as mrkdwn: Slack's own markup in it is escaped first, so
        only what the Markdown translation writes can mention or link."""
        return self.translate_outbound(escape_mrkdwn(text))

    async def settle_card_press(
        self,
        interaction: InboundInteraction,
        label: str,
        *,
        author: str,
        spec: UISpec,
        body: str,
    ) -> None:
        """Take every answering button off the card and say under it who chose
        what; a card takes one answer, so only link buttons stay. Edits the
        message as the press saw it (`_pressed_cards`), leaving the rest of the
        card as it was."""
        ref = interaction.message_ref
        pressed = self._pressed_cards.get(ref) if ref is not None else None
        message = pressed[-1] if pressed else None
        if ref is None or message is None:
            logger.warning(
                "Cannot mark the card press in %s as done: Slack sent no message "
                "with it, so its buttons stay pressable",
                interaction.channel_id,
            )
            return
        chosen = {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"✅ {escape_mrkdwn(interaction.sender_display_name)} chose "
                    f"{escape_mrkdwn(label)}",
                }
            ],
        }
        blocks: list[dict[str, Any]] = []
        for block in message.get("blocks") or []:
            if block.get("type") == "actions":
                links = [e for e in block.get("elements") or [] if e.get("url")]
                if not links:
                    continue
                block = {**block, "elements": links}
            blocks.append(block)
        blocks.append(chosen)
        await self._write_blocks(
            interaction.channel_id, ref, message.get("text") or "", blocks, {}
        )

    async def post_blocks(
        self,
        channel_id: str,
        sender_name: str,
        text: str,
        blocks: list[dict[str, Any]],
        thread_root_id: str | None,
        *,
        reply_broadcast: bool,
    ) -> str:
        """Post a Block Kit message, for what plain text cannot carry.

        Slack-only and deliberately not on `PlatformAdapter`: blocks are
        Slack's own shape, and the platforms that need something like them need
        something different. `text` is what a notification and a client that
        will not render the blocks are left with, so it has to stand alone.

        A refusal raises Slack's `SlackApiError`, as `send_message` does, so
        the caller can tell an archived channel from an outage.
        """
        if not self._web_client:
            raise BridgeOperationError(
                "Cannot post blocks: the Slack client is not connected"
            )

        thread_ts = (
            self._parse_message_ref(thread_root_id)[1]
            if thread_root_id and ":" in thread_root_id
            else thread_root_id
        )
        if len(text) > _MESSAGE_TEXT_MAX:
            logger.warning(
                "The text under a card for Slack channel %s is %d characters, over "
                "the %d Slack takes; it is cut short, with an ellipsis, in the "
                "notification and wherever the card cannot be drawn",
                channel_id,
                len(text),
                _MESSAGE_TEXT_MAX,
            )
            text = text[: _MESSAGE_TEXT_MAX - 1] + "…"
        agent = await self.agent_rendering(sender_name)
        arguments: dict[str, Any] = dict(
            channel=channel_id,
            text=text,
            blocks=blocks,
            username=agent.field_label,
            icon_url=slack_icon_argument(agent.icon_url, sender_name),
            thread_ts=thread_ts,
            unfurl_links=False,
            unfurl_media=False,
            **_publication_metadata(blocks),
        )
        if reply_broadcast and thread_ts:
            arguments["reply_broadcast"] = True
        client = self._web_client
        what = f"post a card to channel {channel_id}"
        try:
            try:
                result = await self._waiting_out_rate_limits(
                    lambda: client.chat_postMessage(**arguments), what=what
                )
            except SlackApiError as exc:
                if exc.response.get("error") not in _BLOCK_FORMAT_ERRORS:
                    raise
                logger.warning(
                    "Slack rejected card blocks in %s (%s); sending its text fallback",
                    channel_id,
                    exc.response.get("error"),
                )
                arguments.pop("blocks")
                result = await self._waiting_out_rate_limits(
                    lambda: client.chat_postMessage(**arguments), what=what
                )
            ts = result.get("ts", "")
            if not ts:
                raise RuntimeError(
                    "Slack accepted a card without returning its message reference."
                )
            return f"{channel_id}:{ts}"
        except SlackApiError as e:
            logger.error("Failed to post blocks to Slack channel %s: %s", channel_id, e)
            raise

    async def find_request_card(
        self,
        channel_id: str,
        thread_root_id: str | None,
        token: str,
        created_at: datetime,
        handle: str | None,
    ) -> str | None:
        """Find a reserved request or activity post by its shared recovery marker.

        `handle` is unused: Slack carries the marker in the message's own
        `block_id`, which is exact and invisible, so there is nothing the
        printed handle would add.
        """
        if self._web_client is None:
            raise RuntimeError(
                "Cannot recover a request card: Slack client not connected."
            )
        cursor = ""
        while True:
            arguments: dict[str, Any] = dict(
                channel=channel_id,
                oldest=str(created_at.timestamp()),
                inclusive=True,
                include_all_metadata=True,
                limit=100,
                cursor=cursor,
            )
            if thread_root_id:
                thread_ts = (
                    self._parse_message_ref(thread_root_id)[1]
                    if ":" in thread_root_id
                    else thread_root_id
                )
                result = await self._web_client.conversations_replies(
                    ts=thread_ts, **arguments
                )
            else:
                result = await self._web_client.conversations_history(**arguments)
            messages: list[dict[str, Any]] = result.get("messages") or []
            for message in messages:
                if not (
                    (self._bot_user_id and message.get("user") == self._bot_user_id)
                    or (self._bot_id and message.get("bot_id") == self._bot_id)
                ):
                    continue
                marker = message.get("metadata") or {}
                if (
                    marker.get("event_type") == "switch_publication"
                    and (marker.get("event_payload") or {}).get("token") == token
                ) or any(
                    block.get("block_id") == f"switch-request:{token}"
                    for block in message.get("blocks", [])
                ):
                    return f"{channel_id}:{message['ts']}"
            metadata: dict[str, Any] = result.get("response_metadata") or {}
            cursor = metadata.get("next_cursor", "")
            if not cursor:
                return None

    async def update_blocks(
        self,
        channel_id: str,
        message_ref: str,
        text: str,
        blocks: list[dict[str, Any]],
    ) -> None:
        """Replace an already posted Block Kit message in place.

        Failure is raised rather than logged, unlike `update_message`. A caller
        editing a card is replacing something a reader is acting on — a request
        card left showing buttons for a request that has already settled invites
        a press that cannot land — so it has to be able to say so instead.
        """
        metadata = _publication_metadata(blocks)
        try:
            await self._write_blocks(channel_id, message_ref, text, blocks, metadata)
        except SlackApiError as exc:
            if exc.response.get("error") not in _BLOCK_FORMAT_ERRORS:
                raise
            logger.warning(
                "Slack rejected updated card blocks in %s (%s); using its text fallback",
                channel_id,
                exc.response.get("error"),
            )
            # Clear stale interactive controls without creating a second post.
            await self._write_blocks(channel_id, message_ref, text, [], metadata)

    async def _write_blocks(
        self,
        channel_id: str,
        message_ref: str,
        text: str,
        blocks: list[dict[str, Any]],
        metadata: dict[str, Any],
    ) -> None:
        """One `chat.update`, with no fallback of its own.

        Separate from `update_blocks` because the text fallback there is only
        right for a message whose blocks Slack has judged malformed. A caller
        recovering a message drawn in two sections must not reach it: that edit
        is refused for the shape of the message rather than the shape of the
        update, and answering it with an empty `blocks` would take a finished
        turn off the screen to fix a spinner.

        `metadata` is passed rather than read off `blocks` because the message
        keeps the token that identifies it whatever its blocks end up being —
        the fallback above clears the blocks and must not clear that with them.
        """
        if not self._web_client:
            raise RuntimeError("Cannot update blocks: Slack client not connected.")
        _, ts = self._parse_message_ref(message_ref)
        if not ts:
            raise ValueError(
                f"Cannot update blocks: invalid message ref {message_ref}."
            )
        await self._web_client.chat_update(
            channel=channel_id,
            ts=ts,
            text=text,
            blocks=blocks,
            **metadata,
        )

    async def post_status(
        self,
        channel_id: str,
        agent_name: str,
        activity: TurnActivity,
        thread_root_id: str | None,
    ) -> str:
        """The turn's plan as a message of the agent's, with nothing above it."""
        remaining = self._rich_update_cooldown.remaining()
        if remaining > 0:
            raise RichContentThrottled(
                retry_after=remaining, text="Waiting for Slack to allow updates."
            )
        plan = self._status_plan(activity)
        try:
            ref = await self.post_blocks(
                channel_id,
                agent_name,
                plan.text,
                plan.blocks,
                thread_root_id,
                reply_broadcast=False,
            )
        except SlackApiError as error:
            throttled = self._throttled(error, plan.text)
            if throttled is not None:
                raise throttled from error
            raise
        self._remember_post_before_status(ref, None)
        return ref

    def _status_plan(self, activity: TurnActivity) -> SlackMessage:
        return render_activity_plan(
            activity.items,
            activity.turn,
            elapsed_seconds=activity.elapsed_seconds,
            interrupt_turn_id=activity.interrupt_turn_id,
            awaiting=activity.awaiting,
            step_seconds=activity.step_seconds,
        )

    async def show_status_on_post(
        self, channel_id: str, message_ref: str, activity: TurnActivity | None
    ) -> None:
        """The post's own blocks, then the turn's plan as its own message
        draws it, stop control and all; or the post's own blocks alone. A post
        that is a status alone is redrawn whole, or deleted."""
        remaining = self._rich_update_cooldown.remaining()
        if remaining > 0:
            raise RichContentThrottled(
                retry_after=remaining, text="Waiting for Slack to allow updates."
            )
        try:
            before = await self._post_before_status(channel_id, message_ref)
            if before is None:
                if activity is None:
                    await self.remove_publication(channel_id, message_ref)
                    self._posts_before_status.pop(message_ref, None)
                else:
                    plan = self._status_plan(activity)
                    await self._write_blocks(
                        channel_id, message_ref, plan.text, plan.blocks, {}
                    )
                return
            text, blocks = before
            if activity is not None:
                # A post Slack holds as text alone shows it only while it has no
                # blocks, so drawing beside it takes the text along.
                body = blocks or [
                    {"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}}
                ]
                blocks = body + self._status_plan(activity).blocks
            await self._write_blocks(channel_id, message_ref, text, blocks, {})
        except SlackApiError as error:
            throttled = self._throttled(error, "Waiting for Slack to allow updates.")
            if throttled is not None:
                raise throttled from error
            raise

    async def _post_before_status(
        self, channel_id: str, message_ref: str
    ) -> tuple[str, list[dict[str, Any]]] | None:
        """An agent's post as it was before any status was drawn on it, or
        None for a post that is a status alone: read from Slack once, then
        remembered."""
        if message_ref in self._posts_before_status:
            return self._posts_before_status[message_ref]
        _, ts = self._parse_message_ref(message_ref)
        result = await self._require_web_client().conversations_replies(
            channel=channel_id, ts=ts, oldest=ts, latest=ts, inclusive=True, limit=1
        )
        found = next(
            (m for m in result.get("messages") or [] if m.get("ts") == ts), None
        )
        if found is None:
            raise BridgeOperationError(
                f"Cannot draw a status on Slack message {message_ref}: not found"
            )
        # A status an earlier process drew is not part of the post: this
        # process never saw the post without it. A post holding a status and
        # nothing else is one `post_status` made.
        held = found.get("blocks") or []
        own = [
            block
            for block in held
            if block.get("type") != "plan" and block.get("block_id") not in STREAM_SLOTS
        ]
        original = (str(found.get("text") or ""), own) if own or not held else None
        self._remember_post_before_status(message_ref, original)
        return original

    def _remember_post_before_status(
        self, message_ref: str, before: tuple[str, list[dict[str, Any]]] | None
    ) -> None:
        self._posts_before_status[message_ref] = before
        while len(self._posts_before_status) > 500:
            self._posts_before_status.popitem(last=False)

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        """Post `content`: the activity for a turn, or the request card.

        A turn's activity is streamed where Slack will take a stream, because
        an append moves one card and leaves the rest of the message — and the
        reader's expanded plan — alone. Everything else, and every thread a
        stream cannot be opened in, is an ordinary Block Kit post.
        """
        if self._streamable(content, thread_root_id):
            assert isinstance(content, TurnActivity) and thread_root_id
            ref = await self._open_stream(
                channel_id, agent_name, content, thread_root_id
            )
            if ref is not None:
                return ref
        message = self._render_rich(content)
        try:
            return await self.post_blocks(
                channel_id,
                agent_name,
                message.text,
                message.blocks,
                thread_root_id,
                # A question threaded under a channel-root message would otherwise
                # be seen only by whoever opens the thread: show it in the channel
                # too. Same message, so its buttons and later edits still work.
                reply_broadcast=isinstance(content, RequestCard)
                and content.asked_at_root,
            )
        except SlackApiError as e:
            # Slack's own failures may have posted the message after all, so
            # they reach the caller as they are rather than as a refusal.
            if _slack_response_field(e, "error") in _SLACK_UNCERTAIN_POST_ERRORS:
                raise
            raise RichContentFailed(
                f"Slack did not accept the message in channel {channel_id} "
                f"({_slack_response_field(e, 'error') or 'no error code'}).",
                text=message.text,
            ) from e

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        """Redraw what `post_rich` posted, in place.

        `agent_name` is not read: a Slack message carries its sender's name
        and face, so the name is never part of what was drawn.

        Chains `SlackApiError` as `RichContentFailed` rather than letting it
        through raw, so a caller that no longer imports this module still
        has one thing to catch.
        """
        remaining = self._rich_update_cooldown.remaining()
        if remaining > 0:
            raise RichContentThrottled(
                retry_after=remaining, text="Waiting for Slack to allow updates."
            )
        stream = self._streams.get(message_ref)
        if stream is not None and isinstance(content, TurnActivity):
            try:
                await self._extend_stream(stream, message_ref, content)
            except _StreamClosed:
                # Slack closes every stream ten minutes after it opens, however
                # recently it was appended to, and marks the steps still
                # running as failed. Edited now, those read right again
                # straight away rather than at the turn's next change.
                pass
            else:
                return
        if message_ref in self._unredrawable:
            if not self._unredrawable[message_ref]:
                self._unredrawable[message_ref] = True
                logger.warning(
                    "Leaving the activity message %s as its stream drew it: it "
                    "holds two sections and Slack takes only one in an edit, so "
                    "redrawing it would replace the turn with its last few "
                    "dozen lines. Anything that changed since the stream closed "
                    "is not shown.",
                    message_ref,
                )
            return
        responder_name = None
        if isinstance(content, RequestCard) and content.responder_external_id:
            user = await self._resolve_user_name(content.responder_external_id)
            responder_name = user.display_name
        # Mention only on first publication, never on redraw or settlement.
        message = self._render_rich(
            replace(content, notify_external_id=None), responder_name=responder_name
        )
        try:
            await self.update_blocks(
                channel_id, message_ref, message.text, message.blocks
            )
        except SlackApiError as error:
            throttled = self._throttled(error, message.text)
            if throttled is not None:
                raise throttled from error
            if error.response.get("error") == _STREAMING_CONFLICT:
                await self._recover_stranded_stream(
                    channel_id, message_ref, content, message
                )
                return
            raise RichContentFailed(
                f"Slack could not update the message in channel {channel_id}: {error}",
                text=message.text,
            ) from error

    async def _recover_stranded_stream(
        self,
        channel_id: str,
        message_ref: str,
        content: RichContent,
        message: SlackMessage,
    ) -> None:
        """Take back a stream this process forgot, or close it if it will not come.

        Reached when Slack refuses an edit because the message is still open as
        a stream nothing here remembers opening — see `_STREAMING_CONFLICT`.
        Slack has just said the message is streaming, and it is still this
        app's own message, so the append it would accept is worth more than the
        edit it refused. An append can rewrite a section; a message a stream
        drew in two of them is one `chat.update` can never replace at all, so
        adopting the stream is the only thing that repairs those rather than
        settling for leaving them alone. It also puts a turn that was still
        running when the process died back on the stream it belongs on, to
        carry on where it stopped instead of finishing as a series of edits.

        The adopted record starts with no memory of what Slack is holding, so
        the next append treats every block as moved and resends the lot — which
        is the repair. The one thing it must not forget is `_STRANDED_BLOCKS`.

        Closing the stream and editing the message is the fallback rather than
        the plan. It is reached when Slack will not take the append after all,
        it ends the retry loop on its own, and it is what this did before it
        could reattach — so a refusal here costs the two-section repair and
        nothing else. A throttle is not a refusal and is left to propagate: the
        adopted record stays, and the next publication appends to it directly
        without going back through a conflict.

        Nor is a stop Slack would not take. By then the append has landed and
        the message is right; only the streaming state is left to clear, and
        the fallback has nothing to offer it but the same refusal a second
        time. It propagates so the turn stays owed — see `_StreamNotClosed`.
        """
        if not isinstance(content, TurnActivity):
            await self._redraw_stranded_stream(channel_id, message_ref, message)
            return
        _, ts = self._parse_message_ref(message_ref)
        if not ts:
            raise ValueError(
                f"Cannot recover an activity stream: invalid message ref {message_ref}."
            )
        stream = _ActivityStream(
            channel_id=channel_id,
            ts=ts,
            opened_at=None,
            blocks=dict(_STRANDED_BLOCKS),
        )
        self._register_stream(message_ref, stream)
        try:
            await self._extend_stream(stream, message_ref, content)
        except (RichContentThrottled, _StreamNotClosed):
            raise
        except RichContentFailed as refused:
            self._streams.pop(message_ref, None)
            logger.warning(
                "The activity stream %s would not take an append after this "
                "process lost its record of it (%s); closing it and drawing the "
                "turn as an ordinary message instead.",
                message_ref,
                refused,
            )
            await self._redraw_stranded_stream(channel_id, message_ref, message)
            return
        logger.warning(
            "Took back the activity stream %s, which Slack still held open after "
            "this process lost its record of it; the turn is drawn on the stream "
            "again rather than edited into the message.",
            message_ref,
        )

    async def _redraw_stranded_stream(
        self, channel_id: str, message_ref: str, message: SlackMessage
    ) -> None:
        """Close a stream this process has forgotten, then draw the turn again.

        The fallback under `_recover_stranded_stream`, for a stream Slack will
        not take an append on after all, and the whole of what that method used
        to do. Closing it is what makes this terminate where there is a stream
        left to close: the message can only be stranded once, so a publication
        that arrives after this one is an ordinary edit whatever happens below.

        Slack also leaves a message in a state where that is not true, and it is
        the common one in practice: the message stays flagged as streaming while
        the stream it refers to is gone, so an edit is refused as streaming and
        both stream calls are refused as `message_not_found`. A delete is
        refused too, so no call clears it, and a message nothing can change is
        not worth asking about again — it is recorded as unredrawable, which is
        what ends the retry, and the attempt that discovered it raises
        `RichContentWedged` so the caller can say so beside the message. It
        keeps whatever the stream last wrote. That is a stale card rather than a
        lost turn, and the alternative is the same two refusals every few
        seconds for as long as the process lives, spending the workspace's rate
        budget on a message that cannot move.

        Either call here can be rate limited instead, and in the one situation
        this exists for that is likely: a restart strands every stream that was
        open, and they are recovered one after another through a budget that
        belongs to the workspace rather than to any of them. So both answer a
        refusal to wait with `RichContentThrottled` and the cooldown behind it,
        which holds the rest of the batch back as well. The message stays
        stranded until the publisher comes back for it, which is the same state
        it was already in.

        The redraw is deliberately `_write_blocks` rather than `update_blocks`.
        A message a stream drew in two sections cannot be edited at all, and the
        turn is already whole on the screen — only the status heading is stale.
        Answering that refusal with the empty-blocks fallback would replace a
        finished turn with nothing, so it is recorded as unredrawable instead
        and left exactly as the stream wrote it.
        """
        client = self._web_client
        if client is None:
            raise RuntimeError("Cannot close an activity stream: Slack disconnected.")
        _, ts = self._parse_message_ref(message_ref)
        if not ts:
            raise ValueError(
                f"Cannot close an activity stream: invalid message ref {message_ref}."
            )
        self._streams.pop(message_ref, None)
        try:
            await client.chat_stopStream(channel=channel_id, ts=ts)
        except SlackApiError as error:
            throttled = self._throttled(error, message.text)
            if throttled is not None:
                raise throttled from error
            code = error.response.get("error")
            if code not in _STREAM_CLOSED_ERRORS:
                raise RichContentFailed(
                    f"Slack refused an edit to {message_ref} because it is still "
                    f"streaming, and would not close the stream either: {code}",
                    text=message.text,
                ) from error
            logger.warning(
                "There is no stream left to close on %s (%s), though Slack still "
                "refuses an edit to it as one that is streaming; redrawing the "
                "message is all that is left to try.",
                message_ref,
                code,
            )
        else:
            logger.warning(
                "Closed the activity stream %s, which Slack still held open after "
                "this process lost its record of it; the turn it belonged to has "
                "already ended.",
                message_ref,
            )
        try:
            await self._write_blocks(
                channel_id,
                message_ref,
                message.text,
                message.blocks,
                _publication_metadata(message.blocks),
            )
        except SlackApiError as error:
            throttled = self._throttled(error, message.text)
            if throttled is not None:
                raise throttled from error
            code = error.response.get("error")
            if code == _STREAMING_CONFLICT:
                self._remember_unredrawable(message_ref, warned=True)
                raise RichContentWedged(
                    f"The activity message {message_ref} is wedged: Slack refuses "
                    "an edit to it as a message that is streaming, and refuses "
                    "both stream calls because the stream is gone. Nothing can be "
                    "sent that changes it, so it keeps whatever it last showed "
                    "and is not asked again. The turn itself is unaffected.",
                    text=message.text,
                ) from error
            if code not in _BLOCK_FORMAT_ERRORS:
                raise RichContentFailed(
                    f"Slack could not update the message in channel {channel_id} "
                    f"after closing its stream: {error}",
                    text=message.text,
                ) from error
            self._remember_unredrawable(message_ref, warned=True)
            logger.warning(
                "The activity message %s was drawn in sections an edit cannot "
                "replace, so it keeps the status its stream last wrote. The turn "
                "itself is complete and stands as it is.",
                message_ref,
            )

    def _throttled(
        self, error: SlackApiError, text: str
    ) -> RichContentThrottled | None:
        """Slack asking to be left alone, as the thing a publisher waits out.

        Starts the cooldown as well as reporting it, because the limit being
        answered is the workspace's and not this message's: the next message
        redrawn would spend the same budget, and there is no point telling one
        caller to wait while another walks into the refusal it was warned
        about.

        Both shapes Slack refuses in. The name comes back on a Web API error
        body; the status comes back when the refusal is the HTTP layer's and
        there is no body worth reading.

        None where the refusal is something else, leaving the caller to make of
        it whatever it was going to.
        """
        if not _rate_limit(error):
            return None
        delay = self._retry_after(error)
        self._rich_update_cooldown.start(delay)
        return RichContentThrottled(retry_after=delay, text=text)

    @staticmethod
    def _retry_after(error: SlackApiError) -> float:
        """How long Slack asked to be left alone for, in seconds."""
        headers = getattr(error.response, "headers", {}) or {}
        try:
            delay = float(headers.get("Retry-After", headers.get("retry-after", 30)))
        except (ValueError, TypeError):
            return 30.0
        return max(1.0, delay) if math.isfinite(delay) else 30.0

    def rich_updates_held_for(self) -> float:
        return self._rich_update_cooldown.remaining()

    def activity_closes_in(self, message_ref: str) -> float | None:
        """Only a stream closes on its own; an ordinary post never does."""
        stream = self._streams.get(message_ref)
        if stream is None or stream.opened_at is None:
            return None
        return max(
            0.0, _STREAM_LIFETIME_SECONDS - (time.monotonic() - stream.opened_at)
        )

    def _streamable(self, content: RichContent, thread_root_id: str | None) -> bool:
        """Whether this is a turn's activity, in a thread a stream can open in.

        A stream needs a thread to live in, a person to be addressed to and the
        workspace's own id, and Slack allows one per thread. An attention post
        and a request card are separate messages by design and stay ordinary
        posts — only the activity, which is the thing that redraws, streams.

        Missing any of those is a degraded draw rather than a broken one: the
        turn still appears, and its plan still collapses on every redraw. That
        is worth a line in the log, so the second group of checks says which
        piece was absent where the first only says this was never a stream.

        A turn that has already ended by the time it is first published does
        not stream either. There is nothing left to append to it, so a stream
        would buy none of what a stream is for — and opening one means closing
        it in the same call, where a close Slack refuses would report a post
        that Slack has already created and populated as one that never
        happened. The caller deletes its delivery reservation on that, and the
        retry posts the turn a second time. An ordinary post has no close to
        refuse, which is the whole reason this is a question of whether to
        open the stream rather than of how to fail once it is open.

        It costs history on a long one: a post carries a single plan block
        where a stream carries three, so a turn past the section limit keeps
        its newest section instead of its newest three. The header says how
        many lines that dropped, and the alternative is a turn Slack holds
        while the caller is told it was never posted — a published turn drawn
        short beats a turn published twice.
        """
        if not isinstance(content, TurnActivity):
            return False
        if content.status_only or content.error_summary:
            return False
        if content.turn.status in TURN_ENDED:
            return False
        missing = (
            "no thread to open it in"
            if thread_root_id is None
            else "no Slack client"
            if self._web_client is None
            else "nobody in the thread to address it to"
            if (requester := self._requester_for(thread_root_id)) is None
            else "the workspace id is unknown"
            if not self._stream_team(requester)
            else None
        )
        if missing is None:
            return True
        logger.info(
            "Not streaming the activity for turn %s (%s); drawing it as an "
            "ordinary message, which collapses an expanded plan on each redraw.",
            content.turn.turn_id,
            missing,
        )
        return False

    def _note_requester(
        self,
        channel_id: str,
        message_ts: str,
        thread_ts: str | None,
        user_id: str | None,
        bot_id: str | None,
        team_id: str,
    ) -> None:
        """Remember who spoke in a thread, so a stream there has an addressee.

        A bot's own post is not somebody waiting on an answer, so it does not
        displace the person who asked.
        """
        if not user_id or bot_id:
            return
        key = (channel_id, thread_ts or message_ts)
        self._thread_requester[key] = _Requester(user_id=user_id, team_id=team_id)
        self._thread_requester.move_to_end(key)
        if len(self._thread_requester) > self._thread_requester_max:
            self._thread_requester.popitem(last=False)

    def _requester_for(self, thread_root_id: str | None) -> _Requester | None:
        """The person a stream in this thread would be addressed to."""
        thread_ts = self._thread_ts_of(thread_root_id)
        if thread_ts is None:
            return None
        channel_id = (thread_root_id or "").split(":", 1)[0]
        return self._thread_requester.get((channel_id, thread_ts))

    def _event_team(self, event: Mapping[str, Any], user_id: str | None) -> str:
        """The workspace a message's sender wrote from: the event says, or a
        message read back after a reconnect, which does not, falls back on
        the one Slack last described them in. Empty when neither knows."""
        return str(
            event.get("user_team")
            or event.get("team")
            or self._user_teams.get(user_id or "", "")
        )

    def _stream_team(self, requester: _Requester) -> str:
        """The workspace a stream to `requester` names: the token's own, or
        on an org-wide install, which has none of its own, the one they wrote
        from. Empty when neither is known."""
        if self._org_install:
            return requester.team_id
        return self._team_id

    async def _open_stream(
        self,
        channel_id: str,
        agent_name: str,
        content: TurnActivity,
        thread_root_id: str,
    ) -> str | None:
        """Open a stream for this turn, or report that there is none to use.

        A refusal is not an error here: every reason Slack declines leaves the
        ordinary post as a working way to draw the turn, so the caller falls
        back to it rather than failing the publication. It is logged at warning
        because a bridge quietly drawing turns the slower way is something an
        operator should be able to see.
        """
        client = self._web_client
        assert client is not None
        thread_ts = self._thread_ts_of(thread_root_id)
        requester = self._requester_for(thread_root_id)
        assert thread_ts is not None and requester is not None
        agent = await self.agent_rendering(agent_name)
        try:
            opened = await client.chat_startStream(
                channel=channel_id,
                thread_ts=thread_ts,
                recipient_user_id=requester.user_id,
                recipient_team_id=self._stream_team(requester),
                task_display_mode="plan",
                username=agent.field_label,
                icon_url=slack_icon_argument(agent.icon_url, agent_name),
            )
        except SlackApiError as error:
            logger.warning(
                "Slack would not open an activity stream for %s in %s (%s); "
                "drawing the turn as an ordinary message instead.",
                agent_name,
                channel_id,
                error.response.get("error"),
            )
            return None
        ts = opened.get("ts")
        if not ts:
            logger.warning(
                "Slack opened an activity stream for %s with no ts; "
                "drawing the turn as an ordinary message instead.",
                agent_name,
            )
            return None
        ref = f"{channel_id}:{ts}"
        stream = _ActivityStream(
            channel_id=channel_id, ts=str(ts), opened_at=time.monotonic()
        )
        self._register_stream(ref, stream)
        # The message exists now. Reported as not posted, the turn would be
        # posted again on the retry, leaving this one empty above it.
        try:
            await self._extend_stream(stream, ref, content)
        except RichContentThrottled as throttled:
            raise RichContentThrottledAfterPost(
                ref=ref, retry_after=throttled.retry_after, text=throttled.text
            ) from throttled
        except RichContentFailed as failed:
            raise RichContentFailedAfterPost(
                str(failed), ref=ref, text=failed.text
            ) from failed
        return ref

    def _register_stream(self, message_ref: str, stream: _ActivityStream) -> None:
        """Hold an open stream, forgetting the oldest if there is no room.

        Shared by a stream this process opened and one it adopted after a
        restart, because the registry is the same in both cases: the only
        record that the message is a stream, and the thing whose loss strands
        it.
        """
        self._streams[message_ref] = stream
        while len(self._streams) > _MAX_OPEN_STREAMS:
            abandoned, _ = self._streams.popitem(last=False)
            logger.warning(
                "Forgetting the activity stream %s to make room; its turn never "
                "ended, so the message is left in its streaming state.",
                abandoned,
            )

    def _settle_stream(self, message_ref: str) -> None:
        """Drop a finished stream, and note whether its message can be redrawn.

        A message a stream drew in two sections cannot be redrawn by anything.
        Measured: `chat.update` refuses a message carrying two plan blocks
        exactly as `chat.postMessage` does, and it refuses it on a message a
        stream itself built — so once the stream has gone, an edit can only
        offer the single section the fallback draws, which is the turn's
        history replaced by its last forty-nine lines.

        Remembering which messages those are is what lets a later publication
        be declined rather than drawn. The message is already showing the turn
        as the stream finally left it, so there is nothing owed to a reader —
        only a revision that landed after the turn ended goes unshown, which is
        why it is said out loud rather than passed over.

        Only a stream whose last append landed comes through here. One that was
        refused, or dropped to make room, has not drawn the end of its turn
        yet, and a collapsed message showing that end beats a whole one that
        stops mid-turn.
        """
        stream = self._streams.pop(message_ref, None)
        if stream is None:
            return
        sections = sum(block.get("type") == "plan" for block in stream.blocks.values())
        if sections < 2:
            return
        self._remember_unredrawable(message_ref, warned=False)

    def _remember_unredrawable(self, message_ref: str, warned: bool) -> None:
        """Note that no edit can replace this message, and whether that is said.

        `warned` is False where the reason has yet to be given, so the first
        publication to be declined says it; True where the caller has already
        said it in terms of its own, which are more use than the general form.
        """
        self._unredrawable[message_ref] = warned
        self._unredrawable.move_to_end(message_ref)
        while len(self._unredrawable) > _MAX_WEDGED_MESSAGES:
            self._unredrawable.popitem(last=False)

    async def _extend_stream(
        self, stream: _ActivityStream, message_ref: str, content: TurnActivity
    ) -> None:
        """Send the sections that moved, and close a finished turn.

        Each goes in its own `blocks` chunk: Slack replaces the block it names
        and leaves the rest of the message — and whatever the reader has open —
        alone.

        One chunk per plan. Slack refuses a `blocks` chunk holding more than a
        single plan block, though any number of such chunks ride in one append.

        The clock lives in the newest section's heading, so a tick rewrites that
        section rather than a header of its own. It is the price of the heading
        being the whole collapsed message: a block has no title to move on its
        own. Settled sections above it do not move, so what a tick costs is the
        section still being filled and never more than one of them.
        """
        client = self._web_client
        if client is None:
            raise RuntimeError("Cannot extend an activity stream: Slack disconnected.")
        if message_ref in self._streams:
            self._streams.move_to_end(message_ref)

        drawn = render_activity_stream(
            content.items,
            content.turn,
            elapsed_seconds=content.elapsed_seconds,
            interrupt_turn_id=content.interrupt_turn_id,
            awaiting=content.awaiting,
            step_seconds=content.step_seconds,
        )
        blocks = drawn.blocks
        spent = drawn.spent_control
        if spent is not None and spent["block_id"] in stream.blocks:
            # A stream keeps a block it is no longer sent — measured — so the
            # turn ending is not enough to take the stop control away. It has to
            # be written over, and only this end knows it was ever there.
            blocks = [*blocks, spent]
        # The same for any other block the stream holds and this draw does not:
        # the sections and control an earlier release drew further down a long
        # turn, which a stream adopted after a restart still shows.
        drawn_ids = {block["block_id"] for block in blocks}
        blocks += [
            {"type": "divider", "block_id": block_id}
            for block_id in stream.blocks
            if block_id not in drawn_ids
        ]
        moved = [
            block for block in blocks if stream.blocks.get(block["block_id"]) != block
        ]
        if moved:
            try:
                await client.chat_appendStream(
                    channel=stream.channel_id,
                    ts=stream.ts,
                    chunks=[{"type": "blocks", "blocks": [block]} for block in moved],
                )
            except SlackApiError as error:
                # Nothing below runs: every path out of here raises. The
                # stream's record of what Slack holds stays as it was, so a
                # retry sends the same chunks rather than assuming they landed.
                self._stream_failed(error, message_ref, drawn.title)
            for block in moved:
                stream.blocks[block["block_id"]] = block
        if content.turn.status in TURN_ENDED:
            await self._close_stream(client, stream, message_ref, drawn.title)

    async def _close_stream(
        self,
        client: AsyncWebClient,
        stream: _ActivityStream,
        message_ref: str,
        text: str,
    ) -> None:
        """Stop the stream, and settle it only once Slack says it is stopped.

        The turn is over and the plan is the record of what it did, so there is
        nothing here to delete. The publisher does not draw a turn that ended
        well a last time: it deletes the message (`removes_finished_status`),
        and `remove_publication` closes the stream on the way.

        A refused stop is the publication failing rather than a detail to log.
        The publisher records a turn as ended on a draw that reported success
        and drops its anchor with it, so a refusal swallowed here is a message
        left in its streaming state that nothing is coming back for — a
        spinner over a finished turn, for good. Raising is what keeps it owed.

        The order matters as much as the raise. Settling forgets the stream,
        and a stream this process has forgotten is one the next publication
        tries to *edit* — which for a turn drawn in two sections there is no
        edit that can hold. Keeping the record until Slack confirms the close
        means the retry appends instead, finds nothing moved, and asks again.

        A rate limit is the likely refusal and the reason this is careful: a
        restart ends every stream it stranded at roughly the same moment,
        through a budget belonging to the workspace rather than to any one of
        them. `_throttled` puts the cooldown behind the whole batch.

        A stream Slack says is already closed is closed, whoever closed it, so
        those settle rather than raise. They are the same refusals an append
        reads as the stream being gone.
        """
        try:
            await client.chat_stopStream(channel=stream.channel_id, ts=stream.ts)
        except SlackApiError as error:
            code = error.response.get("error")
            if code in _STREAM_CLOSED_ERRORS:
                logger.warning(
                    "The activity stream %s was already closed (%s); the turn "
                    "stands as the stream last drew it.",
                    message_ref,
                    code,
                )
                self._settle_stream(message_ref)
                return
            throttled = self._throttled(error, text)
            if throttled is not None:
                raise throttled from error
            raise _StreamNotClosed(
                f"Slack would not close the activity stream {message_ref}: {code}",
                text=text,
            ) from error
        self._settle_stream(message_ref)

    def _stream_failed(
        self,
        error: SlackApiError,
        message_ref: str,
        text: str,
    ) -> NoReturn:
        """Turn a refused append into the failure the caller already handles.

        A stream that has been stopped, timed out, or that this app no longer
        owns, is gone rather than temporarily unwell: forget it so the
        publication is redrawn as an ordinary post rather than appended to
        forever.
        """
        code = error.response.get("error")
        if code in _STREAM_CLOSED_ERRORS:
            self._streams.pop(message_ref, None)
            logger.info(
                "The activity stream %s is no longer accepting appends (%s); "
                "the turn is drawn as an ordinary message from here.",
                message_ref,
                code,
            )
            raise _StreamClosed(
                f"Slack closed the activity stream {message_ref}: {code}", text=text
            ) from error
        throttled = self._throttled(error, text)
        if throttled is not None:
            raise throttled from error
        raise RichContentFailed(
            f"Slack could not extend the activity stream {message_ref}: {error}",
            text=text,
        ) from error

    def _render_rich(
        self, content: RichContent, *, responder_name: str | None = None
    ) -> SlackMessage:
        if isinstance(content, TurnActivity):
            message = (
                render_attention(content.error_summary)
                if content.error_summary
                else render_activity_plan(
                    content.items,
                    content.turn,
                    elapsed_seconds=content.elapsed_seconds,
                    interrupt_turn_id=content.interrupt_turn_id,
                    awaiting=content.awaiting,
                    step_seconds=content.step_seconds,
                )
                if not content.status_only
                else render_activity(
                    content.items,
                    content.turn,
                    elapsed_seconds=content.elapsed_seconds,
                    status_only=content.status_only,
                )
            )
            message = with_mention(
                message, notify_external_id=content.notify_external_id
            )
            if content.publication_token and message.blocks:
                message.blocks[0]["block_id"] = (
                    f"switch-request:{content.publication_token}"
                )
            return message
        assert isinstance(content, RequestCard)
        if content.turn is not None:
            message = render_turn_with_request(
                content.items,
                content.turn,
                content.request,
                content.reference,
                elapsed_seconds=content.elapsed_seconds,
            )
        else:
            message = render_request(
                content.request,
                content.reference,
                responder_external_id=content.responder_external_id,
                responder_name=responder_name,
                unavailable_reason=content.unavailable_reason,
            )
        return with_mention(
            message,
            notify_external_id=content.notify_external_id
            if content.request.state == "open"
            else None,
        )

    async def is_first_reply(
        self, channel_id: str, root_ref: str, message_ref: str
    ) -> bool:
        """Whether this message is the first reply under a thread root.

        Slack's message event names the thread but not the position in it, so
        the thread itself is the only place the answer exists. `messages[0]` is
        always the root, which makes `messages[1]` the first reply and two the
        whole page worth fetching.
        """
        if not self._web_client:
            logger.warning(
                "Cannot read the thread under %s in %s: Slack client not "
                "connected. Treating %s as not the first reply.",
                root_ref,
                channel_id,
                message_ref,
            )
            return False
        _, root_ts = self._parse_message_ref(root_ref)
        _, ts = self._parse_message_ref(message_ref)
        if not root_ts or not ts:
            return False
        try:
            result = await self._web_client.conversations_replies(
                channel=channel_id, ts=root_ts, limit=2
            )
        except Exception as e:
            # Broad because this is on the inbound path of every message: a
            # reset connection or a timed-out read comes out of the client as
            # neither a SlackApiError nor anything else caught above here, and
            # raising here loses the message rather than the answer.
            logger.warning(
                "Could not read the thread under %s in %s: %s. Treating %s as "
                "not the first reply.",
                root_ts,
                channel_id,
                e,
                ts,
            )
            return False
        messages = result.get("messages") or []
        return len(messages) > 1 and messages[1].get("ts") == ts

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """Slack's ephemeral message: one person, in place, and not kept.

        It suits a notice about an answer that did not land. That notice is
        only useful to whoever gave the answer, and only until they give
        another, so leaving nothing behind is the point rather than a
        limitation.

        `actor_name` goes unused here, and that is what being private buys:
        the only person who reads this is the one it is about, so it has
        nobody to name.

        Ephemerals are not deliverable to someone who is not in the channel,
        and Slack says so rather than failing quietly. Nothing here can put
        them there, so it is logged and left.
        """
        if not self._web_client:
            logger.warning(
                "Cannot tell %s in %s that their answer did not land: Slack "
                "client not connected. The notice was: %s",
                actor_ref,
                channel_id,
                text,
            )
            return
        try:
            await self._web_client.chat_postEphemeral(
                channel=channel_id,
                user=actor_ref,
                text=escape_mrkdwn(text),
                thread_ts=self._thread_ts_of(thread_ref),
            )
        except Exception as e:
            # Broad for the same reason `is_first_reply` is: this runs on the
            # inbound path of every message, so raising loses the message and
            # not just the notice.
            logger.warning(
                "Could not tell %s in %s that their answer did not land: %s. "
                "The notice was: %s",
                actor_ref,
                channel_id,
                e,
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
        """An ephemeral message: shown in the channel, in the message's
        thread, to the person who posted it and to nobody else."""
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        await self._web_client.chat_postEphemeral(
            channel=channel_id,
            user=user_id,
            text=self.translate_outbound(content),
            thread_ts=self._thread_ts_of(thread_root_id),
        )

    async def answer_command(self, command: InboundCommand, text: str) -> None:
        """Answer an account command where only its sender sees it.

        A slash command carries a `response_url` (`reply_ref`), which answers
        it ephemerally in whatever conversation it was run, including one this
        app is not in and a person's message to themselves. A command typed
        with `!` has none, and goes the base's way: an ephemeral post, which
        reaches its sender in a channel the app is in, the only place a typed
        command reaches it from.
        """
        if command.reply_ref is not None and await self._answer_by_response_url(
            command.reply_ref, text
        ):
            return
        await super().answer_command(command, text)

    async def _answer_by_response_url(self, url: str, text: str) -> bool:
        """Post an ephemeral answer to a slash command's `response_url`, and
        say whether Slack took it.

        The URL comes from the slash command's verified payload, and is still
        checked to be Slack's before anything is posted to it.
        """
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.scheme != "https" or host not in _RESPONSE_URL_HOSTS:
            logger.error(
                "A Slack slash command carried a response_url that is not "
                "Slack's (%s), so it was not answered there.",
                parts.hostname,
            )
            return False
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    url,
                    json={
                        "response_type": "ephemeral",
                        "text": self._render_outbound(text),
                        "unfurl_links": False,
                        "unfurl_media": False,
                    },
                )
            response.raise_for_status()
        except httpx.HTTPError as e:
            logger.warning("Slack did not take a slash command's answer: %s", e)
            return False
        return True

    def direct_prompt_unavailable(self) -> str | None:
        if self._web_client is None:
            return (
                "Switch's Slack app isn't connected right now, so use the code instead."
            )
        return None

    async def send_direct_prompt(
        self, external_user_id: str, prompt: DirectPrompt
    ) -> str:
        """Message one person in this app's own direct conversation with them.

        Needs the app's Messages tab, which the manifest turns on read-only
        (`own_app_setup.py`): people can read what the app sends and press its
        buttons, but cannot write to it. Each button's id names its position
        and its value carries the prompt's token, the shape a card's position
        buttons have elsewhere, so `_handle_interactive` passes a press on
        untouched.
        """
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        try:
            opened = await self._web_client.conversations_open(users=external_user_id)
            channel = str((opened.get("channel") or {}).get("id", ""))
            if not channel:
                raise DirectMessageUnavailable(
                    "Slack didn't open a conversation with this account, so use "
                    "the code instead."
                )
            body = self._render_outbound(prompt.text)
            posted = await self._web_client.chat_postMessage(
                channel=channel,
                text=body,
                blocks=[
                    {"type": "section", "text": {"type": "mrkdwn", "text": body}},
                    {
                        "type": "actions",
                        "elements": [
                            _prompt_button(prompt, position, label)
                            for position, label in enumerate(prompt.labels, start=1)
                        ],
                    },
                ],
                unfurl_links=False,
                unfurl_media=False,
            )
        except SlackApiError as e:
            raise DirectMessageUnavailable(
                f"Slack wouldn't let Switch message this account "
                f"({e.response.get('error', 'unknown error')}), so use the code "
                "instead. If the Switch app's Messages tab is off, an admin can "
                "turn it on by re-applying the app manifest."
            ) from e
        ts = str(posted.get("ts", ""))
        return f"{channel}:{ts}"

    def direct_prompt_link(self, message_ref: str) -> str | None:
        """Slack's `app_redirect`, which opens the app's conversation with them
        in the desktop app, the browser or on mobile. The team is the one the
        bot authenticated in, which on an Enterprise Grid org is the workspace
        and not the org. An app installed across the org has no workspace of
        its own to name, so the link leaves it to Slack."""
        channel, _, _ = message_ref.partition(":")
        if not self._team_id or self._org_install:
            return f"https://slack.com/app_redirect?channel={channel}"
        return f"https://slack.com/app_redirect?channel={channel}&team={self._team_id}"

    async def settle_direct_prompt(self, message_ref: str, text: str) -> None:
        if not self._web_client:
            logger.warning(
                "Cannot replace Slack prompt %s: client not connected. It was "
                "answered: %s",
                message_ref,
                text,
            )
            return
        channel, _, ts = message_ref.partition(":")
        body = self._render_outbound(text)
        try:
            # Empty attachments take off any preview Slack unfurled under the
            # prompt, which an update otherwise keeps.
            await self._web_client.chat_update(
                channel=channel,
                ts=ts,
                text=body,
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": body}}],
                attachments=[],
                unfurled_attachments=[],
            )
        except Exception as e:
            logger.warning(
                "Could not replace Slack prompt %s: %s. It was answered: %s",
                message_ref,
                e,
                text,
            )

    @classmethod
    def typed_command(
        cls, name: str, argument: str, connection_config: Mapping[str, object]
    ) -> str:
        # Slack runs a slash command typed or pasted as the whole message, and
        # passes its tail through as free text.
        return f"{slash_command(name, connection_config)} {argument}"

    @classmethod
    def link_code_instructions(
        cls, code: str, connection_config: Mapping[str, object]
    ) -> str:
        # A slash command reaches the app from any conversation, including a
        # person's message to themselves, and is answered only to them. The
        # typed form is for a workspace whose app predates the command.
        link = slash_command("link-account", connection_config)
        instructions = (
            f"Type `{link} {code}` from that account anywhere in Slack: "
            "a message to yourself works, and only you see the reply. If Slack "
            f"doesn't know the command, post `!link-account {code}` in a "
            "channel Switch is in."
        )
        # An app the workspace made itself is only as complete as it was made,
        # and only one server should hold its token. Either can leave a tap
        # reaching nobody here, so both are named as possibilities.
        if connection_config.get("event_delivery", "socket_mode") != "webhook":
            instructions += (
                " If tapping a number in Switch's message does nothing, one "
                "possible cause is the Slack app's Interactivity being off: "
                "whoever set up the app can turn it on by pasting this "
                "connection's manifest on the app's App Manifest page. Another "
                "is a second Switch server using the same app token."
            )
        return instructions

    @classmethod
    def unlink_account_instructions(
        cls, name: str, connection_config: Mapping[str, object]
    ) -> str:
        unlink = slash_command("unlink-account", connection_config)
        return f"type `{unlink} {name}` anywhere in Slack (a message to yourself works)"

    def adapt_icon_url(self, icon_url: str) -> str:
        # Overridden for Slack alone: it flattens a transparent avatar onto
        # white. Adjusting here rather than at each call site keeps every place
        # that posts as an agent on the same background.
        return on_slack_background(super().adapt_icon_url(icon_url))

    def slash_invite_hint(self, channel_id: str) -> str:
        # Slack passes a slash command's whole tail through as free text, so the
        # invocation reads exactly like the `!` form.
        invite = slash_command(
            "invite-agent", {"event_delivery": self._config.event_delivery}
        )
        return f"`{invite} @agent-name` — the Slack slash command"

    @classmethod
    def unlinkable_account_reason(cls, external_user_id: str) -> str | None:
        # An app's or a bot's posts are bridged under its `bot_id` (`B…`), and
        # whoever can post through the app (a webhook, a workflow) posts as it.
        if external_user_id == "USLACKBOT" or _SLACK_BOT_ID.match(external_user_id):
            return _SLACK_BOT_ACCOUNT
        return None

    async def account_unlinkable_reason(self, external_user_id: str) -> str | None:
        # An app posting with its bot token is bridged under its bot user's
        # `U…` id, which looks like a person's; only Slack can say otherwise.
        reason = self.unlinkable_account_reason(external_user_id)
        if reason is not None:
            return reason
        if self._web_client is None:
            raise RuntimeError("The Slack bridge is not started, so it cannot be asked")
        try:
            result = await self._web_client.users_info(user=external_user_id)
        except SlackApiError as e:
            if e.response.get("error") == "user_not_found":
                raise LookupError(
                    f"No Slack account {external_user_id} exists on this workspace"
                ) from e
            raise RuntimeError(
                f"Could not ask Slack about account {external_user_id}: {e}"
            ) from e
        except (aiohttp.ClientError, TimeoutError) as e:
            raise RuntimeError(
                f"Could not reach Slack to ask about account {external_user_id}: {e}"
            ) from e
        user = result["user"]
        return _SLACK_BOT_ACCOUNT if user.get("is_bot") else None

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
        drawn: str | None = None,
    ) -> str | None:
        # Renders its own body: every caller of `admin_message` passes Switch
        # Markdown, so the conversion belongs here rather than at each of
        # them — one of them forgetting is how a notice reached a chat with
        # its markup showing.
        # On Slack an admin/system message renders as the Switch app itself —
        # no per-message username/icon override — so it reads as the platform
        # speaking, not an agent. message_type is available for future
        # per-type tweaks (e.g. richer self-mention guidance).
        if not self._web_client:
            raise BridgeOperationError(
                "Cannot post an admin message: the Slack client is not connected"
            )

        thread_ts: str | None = None
        if thread_root_id:
            thread_ts = (
                self._parse_message_ref(thread_root_id)[1]
                if ":" in thread_root_id
                else thread_root_id
            )

        return await self._post_parts(
            channel_id,
            self._admin_body(self.translate_outbound(content), drawn),
            {"thread_ts": thread_ts, "unfurl_links": False, "unfurl_media": False},
        )

    def _admin_card_text(self, content: str, expires_at: datetime | None) -> str:
        """An admin card's Switch Markdown in mrkdwn, ending with when it
        expires, which Slack shows in each reader's own time."""
        text = self.translate_outbound(content)
        if expires_at is None:
            return text
        fallback = expires_at.astimezone(UTC).strftime("%H:%M UTC")
        return f"{text} · expires at <!date^{int(expires_at.timestamp())}^{{time}}|{fallback}>"

    def _admin_card_blocks(
        self, text: str, spec: UISpec | None
    ) -> list[dict[str, Any]]:
        return [
            *(
                {"type": "section", "text": {"type": "mrkdwn", "text": part}}
                for part in split_markdown(text, _SECTION_TEXT_MAX)
            ),
            *(ui_spec_to_blocks(spec, self._card_mrkdwn) if spec is not None else ()),
        ]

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
        """The notice as section blocks with the card's buttons under them,
        posted as the Switch app itself, as `admin_message` posts. A notice
        too long for one message, or blocks Slack refuses as malformed, go
        as `fallback`, which says what to type instead."""
        text = self._admin_card_text(content, expires_at)
        if not self._web_client or len(text) > _MESSAGE_TEXT_MAX:
            return await self.admin_message(channel_id, fallback, thread_root_id)
        blocks = self._admin_card_blocks(text, spec)
        thread_ts = (
            self._parse_message_ref(thread_root_id)[1]
            if thread_root_id and ":" in thread_root_id
            else thread_root_id
        )
        client = self._web_client
        try:
            result = await self._waiting_out_rate_limits(
                lambda: client.chat_postMessage(
                    channel=channel_id,
                    text=text,
                    blocks=blocks,
                    thread_ts=thread_ts,
                    unfurl_links=False,
                    unfurl_media=False,
                ),
                what=f"post a notice with buttons to channel {channel_id}",
            )
        except SlackApiError as exc:
            if exc.response.get("error") not in _BLOCK_FORMAT_ERRORS:
                raise
            logger.warning(
                "Slack rejected the buttons on a notice in %s (%s); posting its text",
                channel_id,
                exc.response.get("error"),
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        ts = result.get("ts", "")
        if not ts:
            raise RuntimeError(
                f"Slack accepted a notice in channel {channel_id} without "
                "returning its message reference."
            )
        return f"{channel_id}:{ts}"

    def draws_admin_cards(self) -> bool:
        return self._web_client is not None

    def opens_secret_forms(self) -> bool:
        return self._web_client is not None

    async def open_secret_form(
        self, interaction: InboundInteraction, form: SecretForm
    ) -> None:
        """`views.open` with the press's `trigger_id`, which Slack honours
        for three seconds after the press."""
        if not self._web_client or not interaction.interaction_id:
            raise RuntimeError("Slack can open no form for this press.")
        await self._web_client.views_open(
            trigger_id=interaction.interaction_id,
            view=secret_form_view(form, interaction.channel_id, interaction.thread_ref),
        )

    async def _handle_secret_submission(self, payload: dict[str, Any]) -> None:
        """A submitted secret form, handed on with the value as a
        `SecretStr`. Slack closed the modal on the acknowledgement, so the
        answer is told beside the press, where `private_metadata` says it
        was. A form that cannot be read is logged by the error's type alone:
        its fields hold the value."""
        view = payload.get("view") or {}
        if view.get("callback_id") != SECRET_FORM_CALLBACK:
            return
        if self._on_secret_answer is None:
            logger.warning("A Slack secret form arrived with nowhere to go")
            return
        user_id = str((payload.get("user") or {}).get("id", ""))
        try:
            meta = json.loads(view["private_metadata"])
            values = view["state"]["values"]
            answer = InboundSecretAnswer(
                channel_id=str(meta["channel_id"]),
                sender_id=user_id,
                sender_name=(await self._resolve_user_name(user_id)).name,
                thread_ref=meta["thread_ref"],
                request_id=str(meta["request_id"]),
                value=SecretStr(str(values["value"]["value"]["value"])),
            )
        except (KeyError, TypeError, ValueError) as error:
            logger.warning(
                "Could not read a Slack secret form from %s (%s); nothing was given",
                user_id,
                type(error).__name__,
            )
            return
        await self._on_secret_answer(answer)

    async def update_admin_card(
        self,
        channel_id: str,
        message_ref: str,
        content: str,
        spec: UISpec | None,
        expires_at: datetime | None,
    ) -> None:
        """Rewrite the notice as `content` with the buttons of `spec`, or
        none."""
        _, ts = self._parse_message_ref(message_ref)
        text = self._admin_card_text(content, expires_at)
        if not self._web_client or not ts or len(text) > _MESSAGE_TEXT_MAX:
            logger.warning(
                "Cannot update the notice %s in %s: %s, so it stays as it was",
                message_ref,
                channel_id,
                "the Slack client is not connected"
                if not self._web_client
                else "its reference names no message"
                if not ts
                else "its new text does not fit one message",
            )
            return
        client = self._web_client
        try:
            await self._waiting_out_rate_limits(
                lambda: client.chat_update(
                    channel=channel_id,
                    ts=ts,
                    text=text,
                    blocks=self._admin_card_blocks(text, spec),
                ),
                what=f"update a notice in channel {channel_id}",
            )
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as error:
            logger.warning(
                "Slack refused to update the notice %s in %s (%s), so it stays "
                "as it was",
                message_ref,
                channel_id,
                error,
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
        """Upload a file natively via files_upload_v2.

        Slack's file upload cannot carry the per-message username/icon
        override that send_message uses, so the file post renders as the
        Switch app itself; the sender's identity is preserved by bolding
        their name in the comment. The upload's shared-message ts is pulled
        from the response when Slack provides it (v2 completes the share
        asynchronously, so it may be absent — then no ref is returned and
        replies to the file won't thread back to the room).
        """
        if not self._web_client:
            logger.error("Cannot send attachment: Slack client not connected")
            return None

        thread_ts: str | None = None
        if thread_root_id:
            thread_ts = (
                self._parse_message_ref(thread_root_id)[1]
                if ":" in thread_root_id
                else thread_root_id
            )

        label = await self.agent_label_for_body(sender_name)
        comment = (
            f"*{label}*: {self.translate_outbound(caption)}"
            if caption
            else f"*{label}* sent `{filename}`"
        )

        web_client = self._web_client
        try:
            result = await self._waiting_out_rate_limits(
                lambda: web_client.files_upload_v2(
                    channel=channel_id,
                    file=data,
                    filename=filename,
                    initial_comment=comment,
                    thread_ts=thread_ts,
                ),
                what="upload a file",
            )
        except SlackStillRateLimited:
            # The file is shared by the last call of an upload, so nothing of
            # it is in the channel: it is uploaded again later, whole.
            raise
        except SlackApiError as e:
            if self.refused_as_gone(e):
                raise
            logger.error(
                "Failed to upload attachment '%s' to Slack channel %s: %s",
                filename,
                channel_id,
                e,
            )
            return await super().send_attachment(
                channel_id,
                sender_name,
                filename,
                mimetype,
                data,
                caption,
                thread_root_id,
            )

        ts = self._extract_share_ts(result.get("files") or [], channel_id)
        return f"{channel_id}:{ts}" if ts else None

    async def send_attachments(
        self,
        channel_id: str,
        sender_name: str,
        files: list[OutboundAttachment],
        caption: str | None = None,
        thread_root_id: str | None = None,
    ) -> str | None:
        """Upload several files as ONE Slack post, so N files share a single
        message and comment."""
        if not files:
            return None
        if len(files) == 1:
            file = files[0]
            return await self.send_attachment(
                channel_id,
                sender_name,
                file.filename,
                file.mimetype,
                file.data,
                caption,
                thread_root_id,
            )
        if not self._web_client:
            logger.error("Cannot send attachments: Slack client not connected")
            return None

        thread_ts: str | None = None
        if thread_root_id:
            thread_ts = (
                self._parse_message_ref(thread_root_id)[1]
                if ":" in thread_root_id
                else thread_root_id
            )

        names = ", ".join(f"`{file.filename}`" for file in files)
        label = await self.agent_label_for_body(sender_name)
        comment = (
            f"*{label}*: {self.translate_outbound(caption)}"
            if caption
            else f"*{label}* sent {names}"
        )

        web_client = self._web_client
        try:
            result = await self._upload_as_one_post(
                web_client, channel_id, files, comment, thread_ts
            )
        except SlackStillRateLimited:
            raise
        except (SlackApiError, httpx.HTTPError) as e:
            if isinstance(e, SlackApiError) and self.refused_as_gone(e):
                raise
            logger.error(
                "Failed to upload %d attachments to Slack channel %s: %s",
                len(files),
                channel_id,
                e,
            )
            return await super().send_attachments(
                channel_id, sender_name, files, caption, thread_root_id
            )

        ts = self._extract_share_ts(result.get("files") or [], channel_id)
        return f"{channel_id}:{ts}" if ts else None

    async def _upload_as_one_post(
        self,
        client: AsyncWebClient,
        channel_id: str,
        files: list[OutboundAttachment],
        comment: str,
        thread_ts: str | None,
    ) -> Any:
        """What files_upload_v2 does with `file_uploads`, with the files'
        upload URLs and bytes sent several at a time. The SDK makes its two
        round trips per file one file after another, and the room's later
        messages wait for the post: many files would hold them up for seconds.
        Each Slack call waits out its own rate limit, so a refusal repeats that
        call, not the files already uploaded."""
        slots = asyncio.Semaphore(_UPLOAD_CONCURRENCY)

        async def upload(
            http: httpx.AsyncClient, file: OutboundAttachment
        ) -> dict[str, str]:
            async with slots:
                issued = await self._waiting_out_rate_limits(
                    lambda: client.files_getUploadURLExternal(
                        filename=file.filename, length=len(file.data)
                    ),
                    what="get an upload URL",
                )
                response = await http.post(issued["upload_url"], content=file.data)
                response.raise_for_status()
                return {"id": issued["file_id"], "title": file.filename}

        async with self._upload_http() as http:
            uploaded = await asyncio.gather(*(upload(http, file) for file in files))
        return await self._waiting_out_rate_limits(
            lambda: client.files_completeUploadExternal(
                files=list(uploaded),
                channel_id=channel_id,
                initial_comment=comment,
                thread_ts=thread_ts,
            ),
            what="upload files",
        )

    @staticmethod
    def _extract_share_ts(
        files: list[dict[str, object]], channel_id: str
    ) -> str | None:
        """The ts of the message that shared an uploaded file into the channel,
        when the upload response already carries it."""
        for file in files:
            shares = file.get("shares")
            if not isinstance(shares, dict):
                continue
            for scope in ("public", "private"):
                entries = shares.get(scope)
                if isinstance(entries, dict):
                    for entry in entries.get(channel_id, []):
                        ts = entry.get("ts")
                        if ts:
                            return str(ts)
        return None

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        if not self._web_client:
            logger.error("Cannot update message: Slack client not connected")
            return

        _, ts = self._parse_message_ref(message_ref)
        if not ts:
            logger.error("Cannot update message: invalid message ref %s", message_ref)
            return

        client = self._web_client
        try:
            await self._waiting_out_rate_limits(
                lambda: client.chat_update(channel=channel_id, ts=ts, text=new_content),
                what=f"edit message {message_ref}",
            )
        except SlackApiError as e:
            logger.error("Failed to update Slack message %s: %s", message_ref, e)

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        if not self._web_client:
            logger.error("Cannot delete message: Slack client not connected")
            return

        _, ts = self._parse_message_ref(message_ref)
        if not ts:
            logger.error("Cannot delete message: invalid message ref %s", message_ref)
            return

        try:
            await self._web_client.chat_delete(channel=channel_id, ts=ts)
        except SlackApiError as e:
            logger.error("Failed to delete Slack message %s: %s", message_ref, e)

    async def remove_publication(self, channel_id: str, message_ref: str) -> None:
        if not self._web_client:
            raise RemovalFailed("Slack client not connected.")

        _, ts = self._parse_message_ref(message_ref)
        if not ts:
            raise RemovalFailed(f"Not a Slack message reference: {message_ref}.")

        await self._stop_stream_being_removed(self._web_client, message_ref)
        try:
            await self._web_client.chat_delete(channel=channel_id, ts=ts)
        except SlackApiError as error:
            throttled = self._throttled(
                error,
                f"Waiting for Slack to allow {message_ref} to be deleted.",
            )
            if throttled is not None:
                raise throttled from error
            refusal = error.response.get("error")
            if refusal != "message_not_found":
                raise RemovalFailed(
                    f"Slack would not delete {message_ref}: {refusal}."
                ) from error
            # Slack says the same thing about a message already deleted and
            # about an address it has never seen. The address here is the one
            # Slack gave us when it accepted the card, so the first reading is
            # the one that fits — but it is worth a line, because the second
            # reading is what a deletion by hand or a channel-wide purge would
            # also look like.
            logger.warning(
                "Slack card %s was already gone when it was taken back.", message_ref
            )
        self._unredrawable.pop(message_ref, None)

    async def _stop_stream_being_removed(
        self, client: AsyncWebClient, message_ref: str
    ) -> None:
        """Close the activity stream in a message about to be deleted, if any.

        A turn that ends well has its message deleted rather than drawn a last
        time (`removes_finished_status`), so nothing else closes its stream.
        Closing it first means a deletion Slack refuses leaves a message that
        has stopped, rather than one spinning over a turn that is over.

        The stream is forgotten either way: the message is going, and a stop
        Slack refuses is said out loud rather than allowed to hold the deletion
        up, which is what the reader is owed.
        """
        stream = self._streams.pop(message_ref, None)
        if stream is None:
            return
        try:
            await client.chat_stopStream(channel=stream.channel_id, ts=stream.ts)
        except SlackApiError as error:
            logger.warning(
                "Slack would not close the activity stream %s before it is "
                "deleted (%s); deleting it anyway.",
                message_ref,
                error.response.get("error"),
            )

    # ── Typing ───────────────────────────────────────────────────────────────

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        if not self._web_client:
            return

        if is_typing:
            # Slack has no native bot typing API, so the indicator is a real
            # posted message that must be explicitly deleted. Clear any leftover
            # from a previous turn first, then post a fresh one in the current
            # thread — never recycle a stale placeholder (it may sit in a
            # different thread and would otherwise linger across turns).
            await self._clear_thinking(channel_id, sender_name)

            thread_ts = self._last_thread_ts.get(channel_id)

            agent = await self.agent_rendering(sender_name)
            try:
                result = await self._web_client.chat_postMessage(
                    channel=channel_id,
                    text="_thinking..._",
                    username=agent.field_label,
                    icon_url=slack_icon_argument(agent.icon_url, sender_name),
                    thread_ts=thread_ts,
                )
                ts = result.get("ts")
                if ts:
                    self._thinking_ts[(channel_id, sender_name)] = str(ts)
            except SlackApiError:
                logger.exception("Failed to post thinking indicator in %s", channel_id)
        else:
            await self._clear_thinking(channel_id, sender_name)

    async def _clear_thinking(self, channel_id: str, sender_name: str) -> None:
        if not self._web_client:
            return
        ts = self._thinking_ts.pop((channel_id, sender_name), None)
        if not ts:
            return
        try:
            await self._web_client.chat_delete(channel=channel_id, ts=ts)
        except SlackApiError:
            logger.exception("Failed to delete thinking indicator in %s", channel_id)

    # ── SDK activity reactions ────────────────────────────────────────────────

    async def _mark_being_read(
        self,
        channel_id: str,
        thread_ts: str | None,
        *,
        mark: ActivityMark,
        on: bool,
        force: bool = False,
    ) -> None:
        """Mark the asking message and cache expected Slack reaction refusals.

        The memory of what is already there is per reaction, because the two
        are independent: a queued prompt that starts running loses one mark and
        keeps the other, and a message can carry another turn's working mark
        while this one is still waiting. A message Slack says does not exist is
        not per reaction — there is nothing there to carry either.

        Not finding the message is only good news one way round. Nothing was
        put on a message that is not there, so an addition it refuses has
        nothing left over; a removal it refuses is indistinguishable from one
        against a message that is there, which would leave a mark the caller
        has been told is gone. Neither the caller nor this cache can tell those
        apart, so the removal is said out loud rather than passed over in
        silence.

        A rate limit is neither: the mark is still wanted and the call will
        work later, so the window Slack named is waited out rather than spent
        asking. The caller is told the mark did not land, which is what keeps
        it asking again afterwards.
        """
        ts = thread_ts
        if not ts or not self._web_client:
            return
        message = (channel_id, ts)
        key = (channel_id, ts, mark)
        if not force and on == (key in self._marked):
            return
        if message in self._unmarkable:
            if not on:
                logger.warning(
                    "Not asking Slack to take the %s reaction off %s in %s: it "
                    "could not find that message earlier. A reaction still on a "
                    "message that does exist will stay there.",
                    mark,
                    ts,
                    channel_id,
                )
            return
        waiting = self._reactions_cooldown.remaining()
        if waiting > 0:
            raise SlackReactionsRateLimited(
                f"Slack is rate limiting reactions; not asking for {waiting:.0f}s."
            )

        try:
            if on:
                await self._web_client.reactions_add(
                    channel=channel_id, timestamp=ts, name=_REACTION[mark]
                )
                self._marked.add(key)
            else:
                await self._web_client.reactions_remove(
                    channel=channel_id, timestamp=ts, name=_REACTION[mark]
                )
                self._marked.discard(key)
        except SlackApiError as e:
            error = e.response.get("error", "")
            # Already there, or already gone: the end state is what was wanted,
            # so record it and say nothing.
            if error in ("already_reacted", "no_reaction"):
                self._marked.add(key) if on else self._marked.discard(key)
                return
            if error == "message_not_found":
                # There is no message to mark, and there will not be one later.
                if not on:
                    logger.warning(
                        "Slack could not find %s in %s to take the %s reaction "
                        "off. A reaction still on a message that does exist "
                        "will stay there.",
                        ts,
                        channel_id,
                        mark,
                    )
                self._unmarkable[message] = None
                if len(self._unmarkable) > self._unmarkable_max:
                    self._unmarkable.popitem(last=False)
                return
            if (
                error == "ratelimited"
                or getattr(e.response, "status_code", None) == 429
            ):
                delay = _retry_after_seconds(e)
                self._reactions_cooldown.start(delay)
                raise SlackReactionsRateLimited(
                    f"Slack is rate limiting reactions; not asking for {delay}s."
                ) from e
            if force:
                raise
            logger.warning(
                "Could not %s the %s reaction on %s in %s: %s",
                "add" if on else "remove",
                mark,
                ts,
                channel_id,
                error or e,
            )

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
        """Mark the asking message, accepting either a timestamp or channel:ts.

        The SDK publication journal owns concurrent turn claims. ``force``
        reconciles Slack's reaction after a restart despite the local cache.

        `agent_name` is not used: every agent speaks as the one app here, so
        there is a single reaction on the message whoever is working behind
        it, and adding it twice or removing one agent's while another is
        still running would both be the same mark.
        """
        await self._mark_being_read(
            channel_id,
            self._thread_ts_of(message_ref),
            mark=mark,
            on=on,
            force=force,
        )

    @staticmethod
    def _thread_ts_of(thread_root_id: str | None) -> str | None:
        if not thread_root_id:
            return None
        return (
            thread_root_id.split(":", 1)[1] if ":" in thread_root_id else thread_root_id
        )

    # ── Channel creation ──────────────────────────────────────────────────────

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        if not self._web_client:
            raise RuntimeError("Slack client not connected")

        if channel_type in ("group", "direct"):
            raise ValueError(
                f"Cannot create {channel_type} channels — they are initiated from the messaging platform"
            )

        is_private = channel_type == "channel_private"
        created = await self._create_conversation(
            self.channel_name_for(name), is_private=is_private, named_by_caller=True
        )
        self._channel_name_cache[created.id] = created.name

        try:
            await self._web_client.conversations_setTopic(
                channel=created.id, topic=topic
            )
        except SlackApiError as e:
            logger.warning(
                "Failed to set topic for Slack channel %s: %s", created.name, e
            )

        return created

    async def _create_conversation(
        self, channel_name: str, *, is_private: bool, named_by_caller: bool
    ) -> CreatedChannel:
        """Create a channel named `channel_name`, or that name with a random
        suffix if Slack says it is taken. Any other refusal raises what
        `_channel_creation_refused` makes of it."""
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        team_id = await self._team_argument(f"make Slack channel #{channel_name}")
        try:
            result = await self._web_client.conversations_create(
                name=channel_name, is_private=is_private, team_id=team_id
            )
        except SlackApiError as error:
            if _slack_response_field(error, "error") != "name_taken":
                raise _channel_creation_refused(
                    error, channel_name, named_by_caller=named_by_caller
                ) from error
            channel_name = f"{channel_name[:71]}-{uuid.uuid4().hex[:8]}"
            try:
                result = await self._web_client.conversations_create(
                    name=channel_name, is_private=is_private, team_id=team_id
                )
            except SlackApiError as retry_error:
                raise _channel_creation_refused(
                    retry_error, channel_name, named_by_caller=named_by_caller
                ) from retry_error
        return CreatedChannel(
            id=result["channel"]["id"],
            name=result["channel"].get("name") or channel_name,
        )

    @classmethod
    def channel_name_for(cls, room_name: str) -> str:
        return re.sub(r"[^a-z0-9_-]", "-", room_name.lower()).strip("-")[:80]

    async def retire_channel(self, external_channel_id: str) -> RetireOutcome:
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        try:
            await self._web_client.conversations_archive(channel=external_channel_id)
        except SlackApiError as e:
            error = e.response.get("error")
            if error == "already_archived":
                return RetireOutcome(outcome="archived")
            if error == "not_in_channel":
                return RetireOutcome.failed(
                    "The Switch app is no longer in this Slack channel, so it "
                    "cannot archive it"
                )
            return RetireOutcome.failed(
                f"Slack refused to archive the channel: {error}"
            )
        return RetireOutcome(outcome="archived")

    dm_channel_is_private_channel: ClassVar[bool] = True

    async def create_dm_channel(
        self,
        *,
        agent_name: str,
        user_name: str,
        user_external_id: str,
    ) -> str:
        if not self._web_client:
            raise RuntimeError("Slack client not connected")

        raw_name = f"{agent_name}-{user_name}"
        channel_name = (
            re.sub(r"[^a-z0-9_-]+", "-", raw_name.lower()).strip("-")[:80] or "dm"
        )
        channel_id = (
            await self._create_conversation(
                channel_name, is_private=True, named_by_caller=False
            )
        ).id

        try:
            await self._web_client.conversations_invite(
                channel=channel_id, users=user_external_id
            )
        except SlackApiError as e:
            if e.response.get("error") != "already_in_channel":
                raise

        return channel_id

    async def channel_deeplink(self, external_channel_id: str) -> str | None:
        """`slack://channel?team=<workspace>&id=<channel>` — opens the channel
        in the Slack desktop app. Pure: built from the configured workspace id
        and the channel id, no API call needed."""
        if not external_channel_id:
            return None
        return (
            f"slack://channel?team={self._config.workspace_id}&id={external_channel_id}"
        )

    async def channel_web_url(self, external_channel_id: str) -> str | None:
        """`https://app.slack.com/client/<workspace>/<channel>` — web-safe link
        that opens the channel in Slack (web or desktop app)."""
        if not external_channel_id or not self._config.workspace_id:
            return None
        return f"https://app.slack.com/client/{self._config.workspace_id}/{external_channel_id}"

    async def home_deeplink(self) -> str | None:
        """`slack://open?team=<workspace>` — opens this workspace in the Slack
        desktop app, matching the scheme `channel_deeplink` already uses."""
        if not self._config.workspace_id:
            return None
        return f"slack://open?team={self._config.workspace_id}"

    async def check_channel_usable(self, channel_id: str) -> None:
        """The channel exists, Slack lets the app see it, and the app is in it.

        Slack reports a private channel the app is not in as not found, so
        the two are said together.

        A public channel the app is not in is refused too, not joined: the
        app has neither `channels:join` nor `chat:write.public`, so in such a
        channel it could not post and Slack would send it no events. Binding
        it would make a room that looks set up and never works."""
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        try:
            result = await self._web_client.conversations_info(channel=channel_id)
        except SlackApiError as error:
            reason = str(error.response.get("error") or error)
            if reason == "channel_not_found":
                raise ChannelNotUsable(
                    f"Slack cannot find channel {channel_id} (channel_not_found). "
                    "Check the id, and for a private channel add the Switch app "
                    "to it first."
                ) from error
            raise BridgeOperationError(
                f"Slack would not describe channel {channel_id}: {reason}."
            ) from error
        channel = result["channel"]
        if channel.get("is_im") or channel.get("is_mpim"):
            return
        if not channel.get("is_member"):
            raise ChannelNotUsable(
                f"The Switch app is not in Slack channel {channel_id} "
                "(not_in_channel), so it could not post or read there. Add it "
                "to the channel (/invite @Switch, public or private), then "
                "try again."
            )

    async def is_channel_member(self, channel_id: str, external_user_id: str) -> bool:
        """From `conversations.members`, page by page, stopping at the person.

        Needs `channels:read` for a public channel, `groups:read` for a private
        one, `im:read` / `mpim:read` for a direct or group message."""
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        cursor: str | None = None
        try:
            while True:
                page = await self._web_client.conversations_members(
                    channel=channel_id, limit=200, cursor=cursor
                )
                if external_user_id in (str(m) for m in page.get("members") or []):
                    return True
                cursor = (page.get("response_metadata") or {}).get(
                    "next_cursor"
                ) or None
                if not cursor:
                    return False
        except SlackApiError as error:
            reason = str(error.response.get("error") or error)
            raise BridgeOperationError(
                f"Slack would not say who is in channel {channel_id}: {reason}."
            ) from error

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        result = await self._web_client.conversations_info(channel=channel_id)
        channel = result["channel"]
        if channel.get("is_im") or channel.get("is_mpim"):
            return "lobby"
        if channel.get("is_private") or channel.get("is_group"):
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
        if not self._web_client:
            raise RuntimeError(
                "Cannot add users to channel: Slack client not connected"
            )

        failed: list[str] = []
        for user_id in user_external_ids:
            try:
                await self._web_client.conversations_invite(
                    channel=channel_id, users=user_id
                )
            except SlackApiError as e:
                if e.response.get("error") != "already_in_channel":
                    logger.error(
                        "Failed to invite Slack user %s to channel %s: %s",
                        user_id,
                        channel_id,
                        e,
                    )
                    failed.append(user_id)
        return failed

    async def remove_users_from_channel(
        self, channel_id: str, user_external_ids: list[str]
    ) -> list[str]:
        """Take people out of a channel with `conversations.kick`.

        Someone already gone is success. Slack refuses to remove anyone from
        #general and anyone the app may not remove (a workspace owner, for
        one); those come back as failed, for the caller to say so.
        """
        if not self._web_client:
            raise RuntimeError(
                "Cannot remove users from channel: Slack client not connected"
            )
        failed: list[str] = []
        for user_id in user_external_ids:
            try:
                await self._web_client.conversations_kick(
                    channel=channel_id, user=user_id
                )
            except SlackApiError as e:
                if e.response.get("error") != "not_in_channel":
                    logger.error(
                        "Failed to remove Slack user %s from channel %s: %s",
                        user_id,
                        channel_id,
                        e,
                    )
                    failed.append(user_id)
        return failed

    def can_list_channel_members(
        self, channel_id: str, channel_type: str | None
    ) -> bool:
        """Slack lists the members of every conversation the app is in."""
        return True

    async def list_channel_members(
        self, channel_id: str, *, known_people: Collection[str] = ()
    ) -> ChannelMembers | None:
        """The people in a channel, from `conversations.members`, page by page.

        Bots (Slackbot, every app's bot user, this app's own) and deactivated
        accounts are left out. Telling them apart takes a look at each member
        Switch does not already know as a person (`known_people`), done once
        per person per run (`_describe_users`). Anyone Slack would not
        describe is left out, and the listing is then marked incomplete, as is
        one whose pages stopped short: a person missing from it is not proof
        they left.
        """
        if not self._web_client:
            raise RuntimeError(
                "Cannot list channel members: Slack client not connected"
            )
        ids: list[str] = []
        complete = True
        cursor: str | None = None
        try:
            while True:
                page = await self._web_client.conversations_members(
                    channel=channel_id, limit=200, cursor=cursor
                )
                ids.extend(str(member) for member in page.get("members") or [])
                cursor = (page.get("response_metadata") or {}).get(
                    "next_cursor"
                ) or None
                if not cursor:
                    break
        except SlackApiError as e:
            logger.warning(
                "Could not list every member of Slack channel %s: %s", channel_id, e
            )
            complete = False

        known = set(known_people)
        members: dict[str, str] = {}
        unknown: list[str] = []
        for user_id in ids:
            if user_id == self._bot_user_id:
                continue
            if user_id in known:
                # A person already: asking Slack again is what made a start
                # over a big workspace cost thousands of calls.
                members[user_id] = ""
            elif user_id not in self._not_a_person:
                unknown.append(user_id)
        if unknown and not await self._describe_users(unknown):
            complete = False
        for user_id in ids:
            if user_id in members or user_id == self._bot_user_id:
                continue
            excluded = self._not_a_person.get(user_id)
            if excluded is None:
                complete = False
                continue
            if not excluded:
                members[user_id] = self._user_cache[user_id].name
        return ChannelMembers(members=members, complete=complete)

    #: Up to this many members to look up one at a time; more than that and
    #: the whole workspace's user list is read instead, a page per 200.
    _DESCRIBE_ONE_BY_ONE = 40
    #: Pause between one-at-a-time lookups: `users.info` allows about 100 a
    #: minute, shared with everything else the bot does.
    _DESCRIBE_PAUSE = 0.7

    async def _describe_users(self, user_ids: list[str]) -> bool:
        """Learn whether each of these Slack users is a person, into
        `_not_a_person` and `_user_cache`. Returns False if any lookup failed.

        A few are looked up one by one, paced; many are found in one paged
        read of the workspace's users, which is far fewer calls than one per
        member of a big channel.
        """
        assert self._web_client is not None
        client = self._web_client

        def learn(user: dict[str, Any]) -> None:
            user_id = str(user.get("id", ""))
            if not user_id:
                return
            excluded = bool(
                user.get("is_bot") or user.get("deleted") or user_id == "USLACKBOT"
            )
            self._not_a_person[user_id] = excluded
            if user.get("team_id"):
                self._user_teams[user_id] = str(user["team_id"])
            if not excluded and user_id not in self._user_cache:
                name = user.get("name", user_id)
                self._user_cache[user_id] = SlackUser(
                    name=name,
                    display_name=(
                        user.get("profile", {}).get("display_name", "")
                        or user.get("real_name", "")
                        or name
                    ),
                )
                self._remember_mention_target(name, user_id)

        ok = True
        if len(user_ids) <= self._DESCRIBE_ONE_BY_ONE:
            for index, user_id in enumerate(user_ids):
                if index:
                    await asyncio.sleep(self._DESCRIBE_PAUSE)
                try:
                    result = await self._rate_limited(
                        lambda: client.users_info(user=user_id),
                        what=f"describe Slack user {user_id}",
                        gave_up="They are not known to be a person or a bot.",
                    )
                except (SlackApiError, SlackKeptRateLimiting) as e:
                    logger.warning("Could not describe Slack user %s: %s", user_id, e)
                    ok = False
                    continue
                learn({"id": user_id, **result["user"]})
            return ok
        try:
            teams = await self._listing_teams()
            for team_id in teams:
                cursor: str | None = None
                while True:
                    page = await self._web_client.users_list(
                        limit=200, cursor=cursor, team_id=team_id
                    )
                    for user in page.get("members") or []:
                        learn(user)
                    cursor = (page.get("response_metadata") or {}).get(
                        "next_cursor"
                    ) or None
                    if not cursor:
                        break
        except (SlackApiError, RuntimeError) as e:
            logger.warning("Could not read every Slack user in the workspace: %s", e)
            ok = False
        return ok

    # ── Agent identity ───────────────────────────────────────────────────────

    def set_bridge_id(self, bridge_id: str) -> None:
        self._bridge_id = bridge_id

    def set_tenant_bridges_reader(
        self, read: Callable[[], Awaitable[frozenset[str]]]
    ) -> None:
        self._read_tenant_bridges = read

    def tenant_bridge_removed(self) -> None:
        """Switch off the groups a removed connection left behind. Before the
        first sync there is nothing to do: that sync starts a pass anyway."""
        if self._group_sweep_requested:
            self._request_group_sweep()

    async def create_agent_identity(self, agent: AgentIdentity) -> None:
        """Give the agent a Slack user group so its name completes on `@`.

        Slack only offers autocomplete for things it knows about, and an agent
        is not a Slack user — one app serves all of them. A user group is the
        one handle an app can mint that still appears in the composer's `@`
        menu, so each agent gets one. The group is left empty: it exists to be
        completable and to arrive as a structured mention, and mentioning it
        notifies nobody.

        The group carries the agent's id in its description, so it stays the
        agent's whatever either side calls it. An existing group is brought in
        line with the agent rather than duplicated.
        """
        if not await self._agent_groups_ready("create an agent user group"):
            return
        self._known_agents[agent.agent_id] = agent
        group_id = self._find_agent_group(agent)
        if group_id is None:
            await self._create_agent_group(agent)
            return
        try:
            await self._align_agent_group(group_id, agent)
        except SlackApiError:
            # The group exists and answers to the agent's handle; what failed
            # is bringing its name or marker in line. Mentions still work, so
            # keep the group and say what is out of step rather than leaving
            # the agent unmentionable.
            self._remember_agent_group(group_id, agent)
            logger.warning(
                "Slack user group %s for agent %s could not be brought in line "
                "with the agent (its name, handle or marker may be out of date); "
                "it is retried when the bridge next starts.",
                group_id,
                agent.name,
                exc_info=True,
            )

    async def remove_agent_identity(self, agent: AgentIdentity) -> None:
        """Retire the agent's group: free its handle, then disable it.

        Slack has no delete for user groups, so disabling is the way to retire
        one. Freeing the handle first lets the name be used again in Slack,
        by a later agent or by anything else. Found by the agent's id, so a
        group renamed in Slack is still found.
        """
        if not await self._agent_groups_ready("remove an agent user group"):
            return
        self._known_agents.pop(agent.agent_id, None)
        group_id = self._agent_group_by_agent.get(
            agent.agent_id
        ) or self._agent_group_ids.get(agent.name.casefold())
        if group_id is None:
            legacy = self._legacy_group_named(agent.name)
            group_id = legacy.group_id if legacy else None
        if group_id is None:
            return
        await self._retire_agent_group(group_id, agent.name)

    async def check_agent_identity_name(
        self, agent_id: str, new_name: str, new_display_name: str | None
    ) -> None:
        if not await self._agent_groups_ready("check a Slack handle"):
            return
        handle = self._usergroup_handle(new_name)
        for group in self._groups.values():
            if group.handle.casefold() != handle.casefold():
                continue
            if group.agent_id == agent_id or (group.ours and group.disabled):
                continue
            raise AgentIdentityConflict(
                f"The Slack handle @{handle} is already used by the user group "
                f"'{group.name}', which is not this agent's. Pick another name, "
                "or free the handle in Slack first."
            )

    async def rename_agent_identity(self, old_name: str, agent: AgentIdentity) -> None:
        """Rename the agent's group in place: same group, new name and handle.

        Renaming keeps the group's id, so mentions already posted in Slack
        still point at it and still reach the agent."""
        if not await self._agent_groups_ready("rename an agent user group"):
            return
        self._known_agents[agent.agent_id] = agent
        group_id = self._agent_group_by_agent.get(
            agent.agent_id
        ) or self._agent_group_ids.get(old_name.casefold())
        if group_id is None:
            await self.create_agent_identity(agent)
            return
        await self._align_agent_group(group_id, agent)

    async def update_agent_identity(self, agent: AgentIdentity) -> None:
        """The display name or description changed: the group's visible name
        and description follow it."""
        await self.create_agent_identity(agent)

    async def learn_agent_identities(self, agents: Sequence[AgentIdentity]) -> None:
        """Read the workspace's user groups and tie ours to these agents, and
        change nothing in Slack. With events delivered over HTTP a message
        reaches whichever process the request lands on, quiet copies included,
        and `_translate_usergroup_mentions` resolves a group mention from what
        this read fills in."""
        if not self._agent_usergroups_available() or not self._web_client:
            return
        self._known_agents = {agent.agent_id: agent for agent in agents}
        await self._load_agent_usergroups()

    async def sync_agent_identities(
        self, agents: Sequence[AgentIdentity]
    ) -> list[tuple[str, BaseException]]:
        """Bring every agent's group in line, then retire groups this bridge
        made for agents that no longer exist.

        That second half is what finishes a delete that could not reach Slack
        at the time. Only groups carrying this bridge's mark are retired: a
        group another Switch installation made in the same workspace, or one
        from before groups carried ids, is never touched.

        The first sync also starts the group sweep (`_sweep_agent_groups`).
        """
        if not self._agent_usergroups_available():
            return []
        if not self._web_client:
            raise RuntimeError("Cannot sync agent user groups: Slack not connected")
        self._known_agents = {agent.agent_id: agent for agent in agents}
        await self._load_agent_usergroups()
        if not self._agent_usergroups_available():
            return []

        failures: list[tuple[str, BaseException]] = []
        for agent in agents:
            try:
                await self.create_agent_identity(agent)
            except Exception as exc:
                failures.append((agent.name, exc))

        mine = self._bridge_mark()
        if mine is None:
            logger.warning(
                "Slack bridge has no bridge id, so user groups left behind by "
                "deleted agents were not looked for"
            )
            return failures

        live = {agent.agent_id for agent in agents}
        leftovers = [
            group
            for group in self._groups.values()
            if group.ours
            and not group.disabled
            and group.agent_id is not None
            and group.agent_id not in live
            and group.bridge_mark == mine
        ]
        for group in leftovers:
            label, handle = group.name, group.handle
            try:
                await self._retire_agent_group(group.group_id, label)
                logger.info(
                    "Retired Slack user group @%s (%s): its agent no longer exists",
                    handle,
                    group.group_id,
                )
            except Exception as exc:
                failures.append((label, exc))

        if not self._group_sweep_requested:
            self._request_group_sweep()
        return failures

    async def _handle_subteam_updated(self, subteam: dict[str, Any]) -> None:
        """Someone changed a user group in Slack. If it is an agent's, put it
        back: agents are named and deleted in Switch, and a group edited in
        Slack would otherwise leave the agent unmentionable."""
        group_id = str(subteam.get("id", ""))
        if not group_id:
            return
        record = self._groups.get(group_id)
        if record is not None:
            record.name = str(subteam.get("name", record.name))
            record.handle = str(subteam.get("handle", record.handle))
            record.description = str(subteam.get("description", record.description))
            record.disabled = bool(subteam.get("date_delete"))
        agent_id = next(
            (aid for aid, gid in self._agent_group_by_agent.items() if gid == group_id),
            None,
        )
        agent = self._known_agents.get(agent_id) if agent_id else None
        if agent is None or record is None:
            return
        if not record.disabled and not self._group_changes(record, agent):
            return
        logger.warning(
            "Slack user group %s for agent %s was changed in Slack (name %r, "
            "handle @%s%s); putting it back. Rename or delete agents in Switch.",
            group_id,
            agent.name,
            record.name,
            record.handle,
            ", disabled" if record.disabled else "",
        )
        try:
            await self._align_agent_group(group_id, agent)
        except Exception:
            logger.exception(
                "Could not put back Slack user group %s for agent %s",
                group_id,
                agent.name,
            )

    # ── Agent user groups ────────────────────────────────────────────────────

    def _agent_usergroups_available(self) -> bool:
        return self._config.agent_usergroups and not self._agent_usergroups_off_reason

    def _disable_agent_usergroups(self, error: str) -> None:
        """Stop attempting user groups on this bridge, saying why, once.

        The setting is on by default, so a workspace that simply cannot host
        user groups is an ordinary situation rather than a misconfiguration —
        but it must not be a silent one, and it must not repeat the complaint
        for every agent on every startup. Latching turns it into one warning
        that names the cause and the consequence.
        """
        if self._agent_usergroups_off_reason:
            return
        self._agent_usergroups_off_reason = error
        logger.warning(
            "Slack agent user groups are unavailable on this workspace (%s): %s "
            "Agent names will not autocomplete in the Slack composer; agents "
            "remain addressable by typing their name.",
            error,
            _USERGROUPS_UNAVAILABLE_ERRORS[error],
        )

    def _require_web_client(self) -> AsyncWebClient:
        if not self._web_client:
            raise RuntimeError("Slack client not connected")
        return self._web_client

    async def _rate_limited(
        self, call: Callable[[], Awaitable[Any]], *, what: str, gave_up: str
    ) -> Any:
        """Run a Slack call, waiting out rate limits rather than losing it.

        Provisioning runs once per agent at startup, so a workspace with more
        agents than the per-minute allowance would otherwise come up with some
        agents mentionable and some not — and the caller only logs, so nothing
        would say which. Waiting keeps the backfill whole; giving up after a
        bounded number of attempts keeps a persistently throttled workspace
        from hanging startup, and says so rather than continuing quietly:
        `gave_up` says what giving up leaves undone.
        """
        for attempt in range(_RATE_LIMIT_MAX_ATTEMPTS):
            try:
                return await call()
            except SlackApiError as e:
                if not _rate_limit(e):
                    raise
                if attempt == _RATE_LIMIT_MAX_ATTEMPTS - 1:
                    raise SlackKeptRateLimiting(
                        f"Slack kept rate-limiting the attempt to {what} after "
                        f"{_RATE_LIMIT_MAX_ATTEMPTS} tries. {gave_up}"
                    ) from e
                delay = _retry_after_seconds(e)
                logger.warning(
                    "Slack rate-limited the attempt to %s; retrying in %ss "
                    "(attempt %d/%d)",
                    what,
                    delay,
                    attempt + 1,
                    _RATE_LIMIT_MAX_ATTEMPTS,
                )
                await asyncio.sleep(delay)
        raise RuntimeError(f"Unreachable: exhausted retries to {what}")

    async def _agent_groups_ready(self, what: str) -> bool:
        if not self._agent_usergroups_available():
            return False
        if not self._web_client:
            raise RuntimeError(f"Cannot {what}: Slack not connected")
        await self._ensure_agent_groups_loaded()
        return self._agent_usergroups_available()

    def _bridge_mark(self) -> str | None:
        return self._bridge_id[:8] if self._bridge_id else None

    def _wanted_group(self, agent: AgentIdentity) -> tuple[str, str, str]:
        """The name, handle and description the agent's group should have.

        The name is what the `@` menu shows next to the handle, so it is the
        agent's display name where it has one; the handle is what people type,
        so it is always the agent's name."""
        tag = _group_tag(agent.agent_id, self._bridge_mark())
        return (
            agent.display_name or agent.name,
            self._usergroup_handle(agent.name),
            _group_description(agent.description, tag),
        )

    def _group_changes(
        self, group: _AgentGroup, agent: AgentIdentity
    ) -> dict[str, str]:
        name, handle, description = self._wanted_group(agent)
        changes: dict[str, str] = {}
        if group.name != name:
            changes["name"] = name
        if group.handle != handle:
            changes["handle"] = handle
        if group.description != description:
            changes["description"] = description
        return changes

    def _legacy_group_named(self, agent_name: str) -> _AgentGroup | None:
        """A group of ours from before groups carried agent ids, which the
        agent can claim by its name."""
        folded = agent_name.casefold()
        for group in self._groups.values():
            if (
                group.ours
                and group.agent_id is None
                and group.name.casefold() == folded
            ):
                return group
        return None

    def _find_agent_group(self, agent: AgentIdentity) -> str | None:
        """The group that is, or should become, this agent's.

        By agent id first. Then a group of ours from before groups carried
        ids, by name. Then a group someone made by hand whose name or handle
        is exactly the agent's: where a workspace will not let the bot create
        groups, making them by hand is the only way to use the feature, and the
        match has to be exact so a workspace's own group is never captured by a
        similarly named agent. Last, a retired group of ours still holding the
        agent's handle, so the handle is reused rather than colliding.
        """
        group_id = self._agent_group_by_agent.get(agent.agent_id)
        if group_id is not None:
            return group_id
        tagged = sorted(
            (g for g in self._groups.values() if g.agent_id == agent.agent_id),
            key=lambda g: g.disabled,
        )
        if tagged:
            return tagged[0].group_id
        legacy = self._legacy_group_named(agent.name)
        if legacy is not None:
            return legacy.group_id
        handle = self._usergroup_handle(agent.name).casefold()
        folded = agent.name.casefold()
        for group in self._groups.values():
            if group.ours:
                continue
            if group.name.casefold() == folded or group.handle.casefold() == handle:
                logger.info(
                    "Adopting existing Slack user group %s for agent %s",
                    group.group_id,
                    agent.name,
                )
                return group.group_id
        for group in self._groups.values():
            if group.ours and group.disabled and group.handle.casefold() == handle:
                return group.group_id
        return None

    async def _align_agent_group(self, group_id: str, agent: AgentIdentity) -> None:
        """Make an existing group match the agent: enabled, named for it, and
        marked as its own."""
        group = self._groups[group_id]
        if group.disabled:
            await self._rate_limited(
                lambda: self._require_web_client().usergroups_enable(
                    usergroup=group_id, team_id=self._group_team_id
                ),
                what=f"re-enable the user group for agent '{agent.name}'",
                gave_up=_PROVISIONING_GAVE_UP,
            )
            group.disabled = False
            logger.info(
                "Re-enabled Slack user group %s for agent %s", group_id, agent.name
            )
        changes = self._group_changes(group, agent)
        if changes:
            await self._update_agent_group(group, agent, changes)
        group.ours = True
        group.agent_id = agent.agent_id
        group.bridge_mark = self._bridge_mark()
        self._remember_agent_group(group_id, agent)

    async def _update_agent_group(
        self, group: _AgentGroup, agent: AgentIdentity, changes: dict[str, str]
    ) -> None:
        """Write `changes` to the group, falling back where Slack refuses a
        part that is decoration rather than meaning: a display name another
        group already uses gives way to the agent's name, and an over-long
        description to the bare marker and tag."""
        while True:
            try:
                await self._rate_limited(
                    lambda: self._require_web_client().usergroups_update(
                        usergroup=group.group_id,
                        name=changes.get("name"),
                        handle=changes.get("handle"),
                        description=changes.get("description"),
                        team_id=self._group_team_id,
                    ),
                    what=f"update the user group for agent '{agent.name}'",
                    gave_up=_PROVISIONING_GAVE_UP,
                )
                break
            except SlackApiError as e:
                error = e.response.get("error", "")
                if error == "name_already_exists" and changes.get("name") not in (
                    None,
                    agent.name,
                ):
                    changes["name"] = agent.name
                    if group.name == agent.name:
                        changes.pop("name")
                    if not changes:
                        break
                    continue
                if error == "description_too_long" and "description" in changes:
                    changes["description"] = (
                        f"{_AGENT_GROUP_MARKER}"
                        f"{_group_tag(agent.agent_id, self._bridge_mark())}"
                    )
                    continue
                if error == "handle_already_exists":
                    raise AgentIdentityConflict(
                        f"Cannot give agent '{agent.name}' the Slack handle "
                        f"@{changes.get('handle', group.handle)}: a channel, person "
                        "or group that is not this agent's already has it."
                    ) from e
                raise
        group.name = changes.get("name", group.name)
        group.handle = changes.get("handle", group.handle)
        group.description = changes.get("description", group.description)
        logger.info(
            "Updated Slack user group %s for agent %s (%s)",
            group.group_id,
            agent.name,
            ", ".join(sorted(changes)),
        )

    async def _create_agent_group(self, agent: AgentIdentity) -> None:
        name, handle, description = self._wanted_group(agent)
        try:
            result = await self._rate_limited(
                lambda: self._create_usergroup(agent, name, handle, description),
                what=f"create a Slack user group for agent '{agent.name}'",
                gave_up=_PROVISIONING_GAVE_UP,
            )
        except SlackApiError as e:
            error = e.response.get("error", "")
            if error in ("handle_already_exists", "name_already_exists"):
                # Something already owns the handle. If it is one of ours the
                # reload finds it; if it is a real group or a channel, say so
                # rather than leaving the agent silently unmentionable.
                await self._load_agent_usergroups()
                group_id = self._find_agent_group(agent)
                if group_id is not None:
                    await self._align_agent_group(group_id, agent)
                    return
                raise RuntimeError(
                    f"Cannot create a Slack user group for agent '{agent.name}': "
                    f"the handle '@{handle}' is already taken by a channel, "
                    "person or group that is not ours. Rename the agent or free "
                    "the handle."
                ) from e
            if error in _USERGROUPS_UNAVAILABLE_ERRORS:
                self._disable_agent_usergroups(error)
                return
            raise

        created = result.get("usergroup") or {}
        group_id = str(created.get("id", ""))
        if not group_id:
            raise RuntimeError(
                f"Slack returned no user group id when creating one for agent "
                f"'{agent.name}'"
            )
        self._groups[group_id] = _AgentGroup(
            group_id=group_id,
            name=str(created.get("name", name)),
            handle=str(created.get("handle", handle)),
            description=str(created.get("description", description)),
            disabled=False,
            ours=True,
            agent_id=agent.agent_id,
            bridge_mark=self._bridge_mark(),
        )
        self._group_handles[group_id] = handle
        self._remember_agent_group(group_id, agent)
        logger.info(
            "Created Slack user group @%s (%s) for agent %s",
            handle,
            group_id,
            agent.name,
        )

    async def _create_usergroup(
        self, agent: AgentIdentity, name: str, handle: str, description: str
    ) -> Any:
        """Create the group, giving way on the parts that are decoration.

        An agent's description is free text, and Slack caps a group's
        description without publishing the limit, so a conservative truncation
        can still be refused: the blurb is dropped then, keeping the marker and
        tag that carry meaning. A display name another group already uses gives
        way to the agent's name, which is unique.
        """
        client = self._require_web_client()
        try:
            return await client.usergroups_create(
                name=name,
                handle=handle,
                description=description,
                team_id=self._group_team_id,
            )
        except SlackApiError as e:
            error = e.response.get("error", "")
            if error == "name_already_exists" and name != agent.name:
                return await self._create_usergroup(
                    agent, agent.name, handle, description
                )
            if error != "description_too_long":
                raise
            logger.warning(
                "Slack rejected the description for agent %s's user group as too "
                "long; creating it with just the marker instead.",
                agent.name,
            )
            return await client.usergroups_create(
                name=name,
                handle=handle,
                description=(
                    f"{_AGENT_GROUP_MARKER}"
                    f"{_group_tag(agent.agent_id, self._bridge_mark())}"
                ),
                team_id=self._group_team_id,
            )

    async def _retire_agent_group(self, group_id: str, agent_name: str) -> None:
        """Free the group's handle, then disable it.

        Freeing the handle is a courtesy, so failing to is a warning; failing
        to disable is not, and raises, because the group would go on
        answering to a deleted agent's name."""
        group = self._groups.get(group_id)
        suffix = group_id[-4:].lower()
        if group is not None and f"-deleted-{suffix}" not in group.handle:
            retired_handle = f"{group.handle}-deleted-{suffix}"
            retired_name = f"{group.name} (deleted {suffix})"
            try:
                await self._rate_limited(
                    lambda: self._require_web_client().usergroups_update(
                        usergroup=group_id,
                        name=retired_name,
                        handle=retired_handle,
                        team_id=self._group_team_id,
                    ),
                    what=f"free the user group handle of agent '{agent_name}'",
                    gave_up=_PROVISIONING_GAVE_UP,
                )
                group.name = retired_name
                group.handle = retired_handle
                self._group_handles[group_id] = retired_handle
            except SlackApiError:
                logger.warning(
                    "Could not free the handle of Slack user group %s for deleted "
                    "agent %s; disabling it with its handle still taken",
                    group_id,
                    agent_name,
                    exc_info=True,
                )
        try:
            await self._rate_limited(
                lambda: self._require_web_client().usergroups_disable(
                    usergroup=group_id, team_id=self._group_team_id
                ),
                what=f"disable the user group of agent '{agent_name}'",
                gave_up=_PROVISIONING_GAVE_UP,
            )
        except SlackApiError as e:
            # Another copy of the bridge, or a person in Slack, got there first.
            if e.response.get("error") != "already_disabled":
                raise
        if group is not None:
            group.disabled = True
        name = self._agent_group_names.pop(group_id, None)
        if name is not None:
            self._agent_group_ids.pop(name.casefold(), None)
        for agent_id, gid in list(self._agent_group_by_agent.items()):
            if gid == group_id:
                del self._agent_group_by_agent[agent_id]
        self.agent_group_directory.discard(
            self._directory_tenant(), self._group_workspace(), group_id
        )
        logger.info("Retired Slack user group %s for agent %s", group_id, agent_name)

    def _request_group_sweep(self) -> None:
        """Ask for a sweep pass, starting the loop if it is not running. Asked
        during a pass, another follows it, so a connection removed meanwhile
        is seen."""
        if self._read_tenant_bridges is None:
            raise RuntimeError("set_tenant_bridges_reader was not called before start")
        if self._group_sweeps_stopped:
            logger.debug(
                "Not sweeping Slack agent user groups: bridge %s has stopped",
                self._bridge_id,
            )
            return
        self._group_sweep_requested = True
        self._group_sweep_idle.clear()
        self._group_sweep_wanted.set()
        if self._group_sweep is None or self._group_sweep.done():
            self._group_sweep = asyncio.create_task(
                self._run_group_sweeps(), name=f"slack-group-sweep-{self._bridge_id}"
            )

    async def _run_group_sweeps(self) -> None:
        """Run `_sweep_agent_groups` when asked and every
        `_GROUP_SWEEP_EVERY_SECONDS`, and again `_GROUP_SWEEP_RETRY_SECONDS`
        after a pass that failed. The hourly pass catches what no request
        does: a connection deleted while nothing ran it, or a leftover someone
        turned back on in Slack."""
        while True:
            self._group_sweep_wanted.clear()
            wait = _GROUP_SWEEP_EVERY_SECONDS
            try:
                await self._sweep_agent_groups()
            except Exception:
                logger.warning(
                    "Could not finish switching off leftover Slack agent user "
                    "groups; trying again in %d minutes",
                    _GROUP_SWEEP_RETRY_SECONDS // 60,
                    exc_info=True,
                )
                wait = _GROUP_SWEEP_RETRY_SECONDS
            if self._group_sweep_wanted.is_set():
                continue
            self._group_sweep_idle.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._group_sweep_wanted.wait(), timeout=wait)
            self._group_sweep_idle.clear()

    def _sweep_verdict(
        self, group: _AgentGroup, mine: str, live_marks: set[str]
    ) -> Literal["leftover", "stays", "untraced"]:
        """What the sweep does with one of our groups that is on.

        - leftover, switched off: a second group for an agent that keeps
          another, made here or by a connection that is gone; or this
          connection's group for an agent the tenant no longer has.
        - stays: the agent's own group, one whose connection still exists, or
          a gone connection's group that is an agent's only one.
        - untraced: one naming no agent or connection, or an agent the tenant
          does not have.

        The agent's group is read as it is now, so one made during a long
        pass is not taken for a second.
        """
        if group.agent_id is None or group.bridge_mark is None:
            return "untraced"
        keeps = self._agent_group_by_agent.get(group.agent_id)
        if keeps is not None:
            if keeps == group.group_id:
                return "stays"
            if group.bridge_mark == mine or group.bridge_mark not in live_marks:
                return "leftover"
            return "stays"
        if group.bridge_mark == mine:
            return "stays" if group.agent_id in self._known_agents else "leftover"
        if group.bridge_mark in live_marks or group.agent_id in self._known_agents:
            return "stays"
        return "untraced"

    async def _sweep_agent_groups(self) -> None:
        """Switch off the groups left behind for the tenant's agents in every
        workspace the token reaches (`_sweep_verdict`).

        Slack's `@` menu shows the groups of every workspace in the org, so a
        gone connection's group shows its agent a second time. That
        connection cannot clear its own: Slack allows about twenty changes a
        minute, and once its app is uninstalled its token is gone. So the
        connection that stays does, at Slack's pace.

        The tenant's connections are read after each workspace is listed: a
        group is made after its connection is stored, so a listed group whose
        connection exists is always seen as live.
        """
        read_tenant_bridges = self._read_tenant_bridges
        if read_tenant_bridges is None:
            raise RuntimeError("set_tenant_bridges_reader was not called before start")
        mine = self._bridge_mark()
        if mine is None or not self._agent_usergroups_available():
            return
        if not self.still_holds():
            # Every hour on each process that once held the bridge.
            logger.debug(
                "Not switching off Slack agent user groups: this process does "
                "not hold the bridge"
            )
            return
        failures: list[Exception] = []
        for team in await self._listing_teams():
            where = f"workspace {team}" if team else "the workspace"
            if self._stopped_holding(where):
                break
            try:
                await self._sweep_workspace(team, where, mine, read_tenant_bridges)
            except Exception as exc:
                exc.add_note(f"while switching off left-behind groups in {where}")
                failures.append(exc)
        if failures:
            raise ExceptionGroup(
                f"Could not finish switching off the Slack agent user groups left "
                f"behind in {len(failures)} workspace(s)",
                failures,
            )

    def _stopped_holding(self, where: str) -> bool:
        """Whether this process no longer holds the bridge, said once where a
        pass stops for it."""
        if self.still_holds():
            return False
        logger.info(
            "Stopped switching off Slack agent user groups at %s: this process "
            "no longer holds the bridge, and whichever does takes it from here",
            where,
        )
        return True

    async def _sweep_workspace(
        self,
        team: str | None,
        where: str,
        mine: str,
        read_tenant_bridges: Callable[[], Awaitable[frozenset[str]]],
    ) -> None:
        """One workspace's part of `_sweep_agent_groups`."""
        client = self._require_web_client()
        try:
            result = await self._rate_limited(
                lambda: client.usergroups_list(team_id=team),
                what=f"list the user groups of {where}",
                gave_up="The sweep tries again later.",
            )
        except SlackApiError as e:
            reason = _sweep_refusal(e)
            if reason is None:
                raise
            self._report_refusal(team, where, "look for", reason)
            return
        self._sweep_refusals.pop((team, "look for"), None)
        live_marks = {bridge_id[:8] for bridge_id in await read_tenant_bridges()}
        live_marks.discard(mine)
        leftovers: list[_AgentGroup] = []
        untraced: list[_AgentGroup] = []
        for raw in result.get("usergroups") or []:
            group = _AgentGroup.from_slack(raw)
            if group is None or not group.ours or group.disabled:
                continue
            verdict = self._sweep_verdict(group, mine, live_marks)
            if verdict == "leftover":
                leftovers.append(group)
            elif verdict == "untraced":
                untraced.append(group)
        self._report_untraced(team, where, untraced)
        if not leftovers:
            return
        logger.info(
            "Switching off %d Slack agent user group(s) in %s that deleted "
            "Switch connections or agents left behind; each agent keeps "
            "this connection's group. About %d minute(s) at Slack's pace.",
            len(leftovers),
            where,
            math.ceil(len(leftovers) * _GROUP_SWEEP_PACE_SECONDS / 60),
        )
        switched_off = await self._switch_off_leftovers(
            team, where, leftovers, mine, live_marks
        )
        logger.info(
            "Switched off %d of %d Slack agent user group(s) left behind in %s",
            switched_off,
            len(leftovers),
            where,
        )

    def _report_refusal(
        self, team: str | None, where: str, step: str, reason: str
    ) -> None:
        """Log that a workspace refused a step of the sweep: at warning when
        Slack's answer to that step there is new, at debug while it stays the
        same."""
        new = self._sweep_refusals.get((team, step)) != reason
        self._sweep_refusals[(team, step)] = reason
        logger.log(
            logging.WARNING if new else logging.DEBUG,
            "Could not %s Slack agent user groups left behind by deleted "
            "connections in %s: %s",
            step,
            where,
            reason,
        )

    def _report_untraced(
        self, team: str | None, where: str, untraced: list[_AgentGroup]
    ) -> None:
        """Log how many groups a pass left alone in a workspace: at info when
        the count changed, at debug otherwise, with the handles at debug."""
        if not untraced:
            self._untraced_groups.pop(team, None)
            return
        changed = self._untraced_groups.get(team) != len(untraced)
        self._untraced_groups[team] = len(untraced)
        logger.log(
            logging.INFO if changed else logging.DEBUG,
            "%d Slack user group(s) marked as Switch agents in %s cannot be "
            "traced to an agent and connection this workspace has, and were left "
            "alone: they may be another Switch's, from before groups named "
            "their connection, or a deleted agent's. Disable them in Slack if "
            "they are not needed.",
            len(untraced),
            where,
        )
        logger.debug(
            "Slack user groups in %s that cannot be traced: %s",
            where,
            ", ".join(f"@{group.handle}" for group in untraced),
        )

    async def _switch_off_leftovers(
        self,
        team: str | None,
        where: str,
        leftovers: list[_AgentGroup],
        mine: str,
        live_marks: set[str],
    ) -> int:
        """Disable `leftovers` in `team` at Slack's pace while this process
        holds the bridge, judging each again first, as groups can change in
        the minutes this takes. Refusals are raised together at the end.
        Returns how many are off."""
        client = self._require_web_client()
        switched_off = 0
        sent = False
        failures: list[Exception] = []
        for group in leftovers:
            if sent:
                await asyncio.sleep(_GROUP_SWEEP_PACE_SECONDS)
            if not self.still_holds():
                break
            if self._sweep_verdict(group, mine, live_marks) != "leftover":
                logger.debug(
                    "Slack user group @%s (%s) in %s is no longer left behind; "
                    "keeping it",
                    group.handle,
                    group.group_id,
                    where,
                )
                continue
            sent = True
            try:
                await self._rate_limited(
                    lambda: client.usergroups_disable(
                        usergroup=group.group_id, team_id=team
                    ),
                    what=f"switch off the user group @{group.handle} in {where}",
                    gave_up="The sweep tries again later.",
                )
            except SlackApiError as e:
                error = e.response.get("error", "")
                reason = _sweep_refusal(e)
                if reason is not None:
                    self._report_refusal(team, where, "switch off", reason)
                    break
                if error != "already_disabled":
                    e.add_note(f"switching off the user group @{group.handle}")
                    failures.append(e)
                    continue
            except Exception as e:
                e.add_note(f"switching off the user group @{group.handle}")
                failures.append(e)
                continue
            switched_off += 1
            self._sweep_refusals.pop((team, "switch off"), None)
            known = self._groups.get(group.group_id)
            if known is not None:
                known.disabled = True
            logger.debug(
                "Switched off Slack user group @%s (%s) in %s, left behind (%s)",
                group.handle,
                group.group_id,
                where,
                group.bridge_mark,
            )
        if failures:
            raise ExceptionGroup(
                f"Slack refused switching off {len(failures)} of {len(leftovers)} "
                f"left-behind user group(s) in {where}",
                failures,
            )
        return switched_off

    def _remember_agent_group(self, group_id: str, agent: AgentIdentity) -> None:
        previous = self._agent_group_names.get(group_id)
        if previous is not None and previous.casefold() != agent.name.casefold():
            self._agent_group_ids.pop(previous.casefold(), None)
        self._agent_group_ids[agent.name.casefold()] = group_id
        self._agent_group_names[group_id] = agent.name
        self._agent_group_by_agent[agent.agent_id] = group_id
        self.agent_group_directory.add(
            self._directory_tenant(), self._group_workspace(), group_id, agent.name
        )

    @staticmethod
    def _usergroup_handle(agent_name: str) -> str:
        """Fold an agent name into a Slack handle.

        Agent names already share Slack's handle character class, so this is
        usually just a lowercase. Anything outside it collapses to a hyphen so
        an unusual name still yields a mentionable handle.
        """
        handle = re.sub(r"[^a-z0-9._-]+", "-", agent_name.casefold())
        return handle.strip("-._") or "switch-agent"

    async def _ensure_agent_groups_loaded(self) -> None:
        if not self._agent_groups_loaded:
            await self._load_agent_usergroups()

    async def _load_agent_usergroups(self) -> None:
        """Rebuild what this bridge knows about the workspace's user groups.

        Ours are recognised by the marker on their description, and tied to
        their agent by the id after it — a workspace's own groups must never be
        mistaken for an agent, or mentioning one would address an agent that
        has nothing to do with it. A group of ours from before groups carried
        ids is tied by its name until its agent claims it.
        """
        if not self._web_client:
            raise RuntimeError("Cannot load Slack user groups: Slack not connected")

        if self._org_install:
            # One group per agent, in Home workspace: Slack's `@` menu already
            # shows the groups of every workspace in the org.
            try:
                self._group_team_id = await self._home_team("keep agent user groups")
            except BridgeOperationError as e:
                if self._org_teams_read_at is None:
                    # Slack did not say which workspaces the app is in: asked
                    # again on the next load, like a list that failed.
                    raise
                logger.warning("%s", e)
                self._disable_agent_usergroups("no_home_workspace")
                self._agent_groups_loaded = True
                return

        try:
            result = await self._rate_limited(
                lambda: self._require_web_client().usergroups_list(
                    include_disabled=True, team_id=self._group_team_id
                ),
                what="list Slack user groups",
                gave_up=_PROVISIONING_GAVE_UP,
            )
        except SlackApiError as e:
            error = e.response.get("error", "")
            if error in _USERGROUPS_UNAVAILABLE_ERRORS:
                # The first call is where a workspace without the plan or the
                # permission finds out, so it is the natural place to give up.
                self._disable_agent_usergroups(error)
                self._agent_groups_loaded = True
                return
            raise

        listed: list[dict[str, Any]] = result.get("usergroups") or []
        # Own groups last, so an agent with a group left by a deleted
        # connection keeps this one, and the sweep switches the other off.
        mine = self._bridge_mark()
        groups = sorted(
            (group for raw in listed if (group := _AgentGroup.from_slack(raw))),
            key=lambda group: group.bridge_mark == mine,
        )

        self._groups = {}
        self._group_handles = {}
        self._agent_group_ids = {}
        self._agent_group_names = {}
        self._agent_group_by_agent = {}
        for group in groups:
            self._groups[group.group_id] = group
            if group.handle:
                self._group_handles[group.group_id] = group.handle
            if not group.ours or group.disabled:
                continue
            agent = self._known_agents.get(group.agent_id) if group.agent_id else None
            if agent is not None:
                self._remember_agent_group(group.group_id, agent)
            elif group.agent_id is None and group.name:
                self._agent_group_ids[group.name.casefold()] = group.group_id
                self._agent_group_names[group.group_id] = group.name

        self.agent_group_directory.replace(
            self._directory_tenant(), self._group_workspace(), self._agent_group_names
        )
        self._agent_groups_loaded = True
        ours = [g for g in self._groups.values() if g.ours]
        logger.info(
            "Loaded %d Slack agent user groups (%d disabled, %d other groups seen)",
            sum(1 for g in ours if not g.disabled),
            sum(1 for g in ours if g.disabled),
            len(self._groups) - len(ours),
        )

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        return []

    # ── Translation ──────────────────────────────────────────────────────────

    def _render_outbound(self, content: str) -> str:
        """Switch Markdown as mrkdwn, where only this bridge's markup is live.

        Slack's own syntax already in the body is escaped before anything is
        translated, the order `_card_mrkdwn` keeps for a card: a `<@U…>` or
        `<!subteam^…>` an agent echoed from a web page or a pasted message
        would otherwise reach whoever it names. What the translation writes
        after that — the `<@U…>` for a name it resolved, a link from Markdown
        — is the only markup Slack reads.

        The app's own mention is put back: it is how a notice from the bridge
        core names the app (`render_app_mention`), and it pages nobody."""
        escaped = escape_body_markup(content)
        if self._bot_user_id:
            escaped = escaped.replace(
                f"&lt;@{self._bot_user_id}&gt;", f"<@{self._bot_user_id}>"
            )
        return self._markdown_to_mrkdwn(self._translate_mentions_to_slack(escaped))

    def defuse_mass_mentions(self, text: str) -> str:
        """Escape Slack's own channel-wide syntax; defuse the words as prose.

        `<!channel>`, `<!here>`, `<!everyone>` and the legacy `<!group>` page
        a channel from any text Slack parses, so this runs on the finished
        mrkdwn as defense in depth. Escaping shows the token as written rather
        than hiding it. The words themselves page nobody on Slack, so they are
        defused only where that leaves code and links exact."""
        return defuse_mass_mention_words_in_prose(
            _SLACK_MASS_MENTION.sub(r"&lt;\1&gt;", text), keep=CODE_AND_URLS
        )

    def escape_label_for_body(self, label: str) -> str:
        """Escape the three characters Slack reserves, over the base defusal.

        `&`, `<` and `>` are how every piece of Slack markup is written, so
        escaping them is what stops a label from writing a link, a user mention
        or a `<!channel>` broadcast in Slack's own syntax.

        That is not on its own enough, which is why this builds on the
        inherited rule rather than replacing it. A label never has to reach
        Slack in Slack's syntax: `_translate_mentions_to_slack` runs over the
        finished body *after* the label is inlined, so a plain `@opsbot` in a
        display name is turned into a real `<!subteam^S…>` by this bridge,
        from text these three replacements do not touch. The `@` the base class
        defuses is what closes that.

        The three replacements themselves are `escape_mrkdwn`, shared with
        anything else that writes mrkdwn for this workspace."""
        return escape_mrkdwn(super().escape_label_for_body(label))

    def translate_inbound(self, raw_message: str) -> str:
        return self._unescape_entities(self._translate_markup(raw_message))

    def _translate_markup(self, raw_message: str) -> str:
        """Rewrite Slack's `<…>` sequences, leaving its entity escaping alone.

        Running this twice changes nothing, which is why a command's arguments
        get only this from the adapter: `CollaborationCore` runs every
        command's arguments through `translate_inbound` again, and the entities
        must be decoded exactly once, or a person's literal `&amp;lt;` would
        reach the agent as `<`.
        """
        return self._translate_links_to_markdown(
            self._translate_channel_links(
                self._translate_mass_mentions_to_markdown(
                    self._translate_mentions_to_markdown(raw_message)
                )
            )
        )

    @staticmethod
    def _unescape_entities(message: str) -> str:
        """Decode `&amp;`, `&lt;` and `&gt;` back to what the person typed.

        Must run after every `<…>` sequence is translated: until then a `<`
        can only be Slack's own markup, because Slack escapes the ones people
        type. Decoding is one pass, so `&amp;lt;` becomes the `&lt;` that was
        typed rather than `<`.
        """
        return _SLACK_ENTITY.sub(
            lambda match: _SLACK_ENTITY_CHARS[match.group(1)], message
        )

    def _translate_channel_links(self, message: str) -> str:
        """Show a channel link `<#C123|general>` as `#general`.

        A link without a label falls back to the channel's cached name, and to
        its id when the name is not known yet.
        """

        def _replace(match: re.Match[str]) -> str:
            channel_id = match.group(1)
            name = match.group(2) or self._channel_name_cache.get(channel_id)
            return f"#{name or channel_id}"

        return _SLACK_CHANNEL_LINK.sub(_replace, message)

    @staticmethod
    def _translate_mass_mentions_to_markdown(message: str) -> str:
        """Show a person's `<!channel>`, `<!here>` or `<!everyone>` as the word.

        Agents read the room's history as text, and the raw code says nothing to
        them. The word wakes no agent, because these names are reserved and
        none can carry them. `group` is the legacy spelling of `channel`.
        """

        def _replace(match: re.Match[str]) -> str:
            word = match.group(1).lower()
            return "@channel" if word == "group" else f"@{word}"

        return _SLACK_MASS_MENTION_WORD.sub(_replace, message)

    @staticmethod
    def _translate_links_to_markdown(message: str) -> str:
        """Convert Slack link syntax `<url|label>` / `<url>` to markdown."""
        message = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"[\2](\1)", message)
        return re.sub(r"<(https?://[^>]+)>", r"\1", message)

    @staticmethod
    def _unwrap_code_span(text: str) -> str:
        """Return the inside of a message that is *entirely* one Slack code span
        (```x``` or `x`), else the stripped text unchanged.

        Slack keeps the backticks in the delivered text, so a `!cmd` in a code
        span no longer starts with "!" and gets treated as chatter instead of a
        command. This happens a lot when people copy-paste a command. Unwrapping
        a whole-message span lets it run, while a span sitting inside prose (e.g.
        "run `!remove-alias @bot` to undo") is left alone.
        """
        stripped = text.strip()
        for fence in ("```", "`"):
            if (
                len(stripped) > 2 * len(fence)
                and stripped.startswith(fence)
                and stripped.endswith(fence)
                and fence not in stripped[len(fence) : -len(fence)]
            ):
                return stripped[len(fence) : -len(fence)].strip()
        return stripped

    def prime_mention_targets(self, targets: dict[str, str]) -> None:
        for name, external_id in targets.items():
            self._remember_mention_target(name, external_id)

    def _remember_mention_target(self, name: str, external_id: str) -> None:
        """Record a name → Slack id pair for outbound mention rendering.

        Slack handles are case-insensitive, so the map is keyed on the folded
        name. App and bot senders also reach here — their `external_id` is a
        `B…` bot id, which cannot form a valid user mention — so only real user
        ids (`U…`, or `W…` on enterprise grid) are kept; emitting `<@B…>` would
        render as broken markup rather than a mention."""
        if not external_id.startswith(("U", "W")):
            return
        self._username_to_id[name.casefold()] = external_id

    def _translate_mentions_to_slack(self, content: str) -> str:
        """Rewrite `@username` to a Slack `<@USER_ID>` mention for users we know,
        so Slack renders the person's display name, and `@agent-name` to the
        agent's user group where one exists, so an agent mention renders as a
        real pill rather than bare text — the same thing a person sees when they
        pick the agent from autocomplete. The group is empty, so rendering the
        mention notifies nobody. Unknown names are left as plain text."""

        def _mention(username: str) -> str | None:
            user_id = self._username_to_id.get(username.casefold())
            if user_id:
                return f"<@{user_id}>"
            group_id = self._agent_group_ids.get(username.casefold())
            return f"<!subteam^{group_id}>" if group_id else None

        def _replace(match: re.Match[str]) -> str:
            # A name may hold `.`, `-` and `_`, but one ending a sentence is
            # punctuation: "thanks @alice." mentions alice.
            username = match.group(1)
            trailing = ""
            while username:
                mention = _mention(username)
                if mention is not None:
                    return mention + trailing
                if username[-1] not in "._-":
                    break
                username, trailing = username[:-1], username[-1] + trailing
            return match.group(0)

        return sub_outside_inline_code(
            r"@([A-Za-z0-9][A-Za-z0-9._-]*)", _replace, content
        )

    # ── Event handling ───────────────────────────────────────────────────────

    async def _handle_socket_event(
        self, client: SocketModeClient, req: SocketModeRequest
    ) -> None:
        """Handle one Socket Mode envelope and acknowledge it.

        An event (a message, someone joining a channel) is stored first and
        acknowledged after. Slack sends an event again when it is not
        acknowledged within three seconds, so a bridge whose process stops in
        between is sent the event again, by then on the process that holds the
        bridge next, instead of losing it; that copy finds the post's rows
        written and writes nothing (`collaboration_core._post_source`). Storing
        that takes longer than `SOCKET_ACK_WITHIN_SECONDS` is acknowledged at
        that point and finishes after, so Slack does not send again an event
        still being stored. Storing that fails within it is not acknowledged,
        so Slack sends the event again.

        A slash command or a button press is acknowledged first, as before:
        Slack never sends one again, and the person waits on the answer.
        """
        if req.type != "events_api":
            await client.send_socket_mode_response(
                SocketModeResponse(envelope_id=req.envelope_id)
            )
            await self.dispatch_event(envelope_type=req.type, payload=req.payload)
            return
        dispatch = asyncio.ensure_future(
            self.dispatch_event(envelope_type=req.type, payload=req.payload)
        )
        try:
            await asyncio.wait({dispatch}, timeout=SOCKET_ACK_WITHIN_SECONDS)
            failed = (
                dispatch.done()
                and not dispatch.cancelled()
                and dispatch.exception() is not None
            )
            if not failed:
                await client.send_socket_mode_response(
                    SocketModeResponse(envelope_id=req.envelope_id)
                )
        finally:
            await dispatch

    async def dispatch_event(
        self, *, envelope_type: str, payload: dict[str, Any]
    ) -> None:
        """Route one Slack event, whichever transport carried it.

        Socket Mode hands over an envelope type and a payload; the public
        webhook parses the same two out of the request it has already proved
        genuine. Everything after that point is identical, so it is written
        once — a dispatch that differed by transport is how the two delivery
        modes would drift into behaving differently for the same event.

        Acknowledgement is *not* here, because the two transports acknowledge
        incompatibly: Socket Mode replies on the socket once an event is
        stored (`_handle_socket_event`), while HTTP acknowledges by returning
        200 to the post. Both must do it promptly and neither can do it for
        the other.
        """
        if envelope_type == "slash_commands":
            await self._handle_slash_command(payload)
            return

        if envelope_type == "interactive":
            await self._handle_interactive(payload)
            return

        if envelope_type != "events_api":
            return

        event = payload.get("event", {})
        event_type = event.get("type")
        event_subtype = event.get("subtype")

        if event_type == "message":
            if event_subtype == "channel_join":
                await self._handle_member_joined_channel(event)
            elif event_subtype in self._RENAME_SUBTYPES:
                await self._handle_channel_renamed(event)
            elif event_subtype in ("channel_leave", "group_leave"):
                await self._handle_member_left_channel(event)
            elif event_subtype == "message_deleted":
                await self._handle_message_deleted(event)
            elif event_subtype == "message_changed":
                await self._handle_message_changed(event)
            else:
                await self._handle_message_event(event)
        elif event_type in self._CHANNEL_REMOVED_EVENTS:
            await self._handle_channel_removed(
                event, deleted=self._CHANNEL_REMOVED_EVENTS[event_type]
            )
        elif event_type == "member_joined_channel":
            await self._handle_member_joined_channel(event)
        elif event_type == "member_left_channel":
            await self._handle_member_left_channel(event)
        elif event_type == "subteam_updated":
            await self._handle_subteam_updated(event.get("subteam") or {})
        elif event_type in ("reaction_added", "reaction_removed"):
            await self._handle_reaction(event, added=event_type == "reaction_added")
        elif event_type == "app_home_opened":
            await self._handle_app_home_opened(event)

    async def _handle_interactive(self, payload: dict[str, Any]) -> None:
        """Someone operated a Block Kit control on one of our messages.

        Only who Slack says acted, which control they operated, and where the
        message sits are read out of the payload. A button's `value` is the
        opaque token this bridge minted when it posted the message, so a payload
        that was replayed or hand-built names nothing its sender was not already
        looking at.

        Where it sits includes the thread, because Slack answers a press with a
        fresh ephemeral post rather than through the interaction, and an
        ephemeral goes to the channel root unless it is told otherwise. Taking
        it from the press means every answer lands beside the control, including
        the refusals that never resolve a session to ask.

        Slack sends one `block_actions` envelope per press, but the field is a
        list, and a press this bridge did not put there is somebody else's.
        """
        if payload.get("type") == "view_submission":
            await self._handle_secret_submission(payload)
            return
        if payload.get("type") != "block_actions":
            return
        if (payload.get("view") or {}).get("type") == "home":
            # The Home tab holds only link buttons, which Slack opens itself.
            return
        if self._on_interaction is None:
            return

        user_id = str((payload.get("user") or {}).get("id", ""))
        container = payload.get("container") or {}
        channel_id = str(
            (payload.get("channel") or {}).get("id", "")
            or container.get("channel_id", "")
        )
        message_ts = str(container.get("message_ts", ""))
        # Same shape `_handle_message_event` normalises: a thread root sets
        # thread_ts == ts once it has replies, and a control on one is at the
        # channel root however many replies hang off it.
        thread_ts = str(
            container.get("thread_ts", "")
            or (payload.get("message") or {}).get("thread_ts", "")
        )
        if thread_ts == message_ts:
            thread_ts = ""
        if not user_id or not channel_id:
            logger.warning("Slack block_actions missing user or channel, skipping")
            return

        user = await self._resolve_user_name(user_id)
        message_ref = f"{channel_id}:{message_ts}" if message_ts else None
        for action in payload.get("actions") or []:
            action_id = str(action.get("action_id", ""))
            value = str(action.get("value") or "")
            if not action_id or not value:
                continue
            card_ref = message_ref if action_id.startswith(UI_ACTION_PREFIX) else None
            message = payload.get("message") or {}
            if card_ref is not None:
                self._pressed_cards.setdefault(card_ref, []).append(message)
            thread_ref = f"{channel_id}:{thread_ts}" if thread_ts else None
            try:
                await self._on_interaction(
                    InboundInteraction(
                        channel_id=channel_id,
                        sender_id=user_id,
                        sender_name=user.name,
                        sender_display_name=user.display_name,
                        action_id=action_id,
                        value=value,
                        picked=ticked_positions(
                            payload, str(action.get("block_id", ""))
                        )
                        if action_id == PICKS_ACTION
                        else [],
                        message_ref=message_ref,
                        thread_ref=thread_ref,
                        interaction_id=str(
                            payload.get("trigger_id") or action.get("action_ts") or ""
                        )
                        or None,
                    )
                )
            except Exception as error:
                # Slack never sends a press again, so a press that fails here
                # is otherwise lost without a word to whoever made it.
                logger.error(
                    "Could not act on a button press by %s in %s: %s",
                    user_id,
                    channel_id,
                    failure_without_message(error),
                )
                await self.tell_actor(
                    channel_id,
                    user_id,
                    user.name,
                    thread_ref,
                    could_not_process({"event_delivery": self._config.event_delivery}),
                )
            finally:
                if card_ref is not None:
                    in_flight = self._pressed_cards[card_ref]
                    in_flight.remove(message)
                    if not in_flight:
                        del self._pressed_cards[card_ref]

    async def _handle_member_joined_channel(self, event: dict[str, object]) -> None:
        user_id = str(event.get("user", ""))
        channel_id = str(event.get("channel", ""))
        if not user_id or not channel_id:
            return

        if user_id == self._bot_user_id:
            # The app itself was invited to / joined the channel. Surface it so
            # the room is auto-created immediately (single-app bridge: there is
            # no per-agent bot join to key off).
            if self._on_app_joined is None:
                return
            channel_type = await self.get_channel_type(channel_id)
            channel_name = await self._resolve_channel_name(channel_id)
            inviter = str(event.get("inviter") or "") or None
            await self._on_app_joined(
                InboundAppJoin(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    channel_name=channel_name,
                    added_by_external_user_id=inviter,
                )
            )
            return

        if self._on_user_joined is None:
            return

        # A bot is not a person, as in `list_channel_members`. Asked again
        # unless already known as a person: a deactivated account can be
        # turned back on. Someone Slack will not describe is still taken in.
        if self._not_a_person.get(user_id) is not False and not (
            await self._describe_users([user_id])
        ):
            logger.warning(
                "Could not tell whether Slack user %s, who joined channel %s, "
                "is a person or a bot; taking them into the room as a person",
                user_id,
                channel_id,
            )
        if self._not_a_person.get(user_id):
            logger.debug(
                "Slack user %s joined channel %s, but is a bot or a deactivated "
                "account, not a person",
                user_id,
                channel_id,
            )
            return

        user = await self._resolve_user_name(user_id)
        channel_type = await self.get_channel_type(channel_id)
        channel_name = await self._resolve_channel_name(channel_id)

        await self._on_user_joined(
            InboundUserJoin(
                channel_id=channel_id,
                channel_type=channel_type,
                external_user_id=user_id,
                external_username=user.name,
                channel_name=channel_name,
            )
        )

    async def _handle_member_left_channel(self, event: dict[str, object]) -> None:
        """Someone left the channel or was taken out of it.

        Slack says so with the channel's own "X has left the channel" post
        (subtype `channel_leave`, or `group_leave` on an older private
        channel), which arrives over the message subscription every install
        already has, and with `member_left_channel` where that event is
        subscribed. Either may come, or both: taking someone out twice is
        nothing the second time. Neither names who removed them.

        The app itself leaving is not a person leaving, and is left alone.
        """
        user_id = str(event.get("user", ""))
        channel_id = str(event.get("channel", ""))
        if not user_id or not channel_id or user_id == self._bot_user_id:
            return
        await self._user_left(
            InboundUserLeave(channel_id=channel_id, external_user_id=user_id)
        )

    # Message subtypes we still treat as real posts. file_share carries uploaded
    # attachments; thread_broadcast is a thread reply also sent to the channel;
    # bot_message is a post from a third-party Slack app (e.g. Datadog alerts).
    # Every other subtype (system lines such as a channel's purpose changing) is
    # skipped; edits and deletions are routed before they reach this.
    _ALLOWED_SUBTYPES = frozenset({"file_share", "thread_broadcast", "bot_message"})

    # The system line Slack posts into a channel when someone renames it,
    # carrying `old_name` and `name`: "channel_name" for a channel, public or
    # private, and "group_name" for a private channel from before Slack made
    # them channels. Read off the message subscriptions the app already has,
    # where the `channel_rename` event would need one more and a reinstall.
    _RENAME_SUBTYPES = frozenset({"channel_name", "group_name"})

    # A channel deleted (True) or archived (False). "group_*" is a private
    # channel from before Slack made them channels.
    _CHANNEL_REMOVED_EVENTS: ClassVar[dict[str, bool]] = {
        "channel_deleted": True,
        "group_deleted": True,
        "channel_archive": False,
        "group_archive": False,
    }

    async def _handle_channel_removed(
        self, event: dict[str, object], *, deleted: bool
    ) -> None:
        channel_id = event.get("channel")
        if not isinstance(channel_id, str) or not channel_id:
            logger.warning(
                "Slack %s event without a channel, skipping", event.get("type")
            )
            return
        await self.report_channel_removed(channel_id, deleted=deleted)

    async def _handle_message_deleted(self, event: dict[str, object]) -> None:
        """A post deleted in Slack. A deleted file is reported by Slack only
        as `file_deleted`, naming a file id Switch does not keep, so it is
        followed only when Slack also changes or deletes the post it was in."""
        channel_id = str(event.get("channel") or "")
        deleted_ts = str(event.get("deleted_ts") or "")
        if not channel_id or not deleted_ts:
            logger.warning(
                "Slack message_deleted event without a channel or deleted_ts, skipping"
            )
            return
        await self.report_message_deleted(channel_id, f"{channel_id}:{deleted_ts}")

    async def _handle_reaction(self, event: dict[str, object], *, added: bool) -> None:
        """A reaction added to a message, or taken off one. Slack names it by
        its short name (`thumbsup`, `+1::skin-tone-2`) and does not say
        whether it is one of the workspace's own emoji, so a name the
        telemetry table does not know is counted as `other`. Only reactions
        on messages, and never the bridge bot's own marks."""
        item = event.get("item")
        user_id = str(event.get("user") or "")
        reaction = str(event.get("reaction") or "")
        if not isinstance(item, dict) or item.get("type") != "message":
            return
        channel_id = str(item.get("channel") or "")
        ts = str(item.get("ts") or "")
        if not channel_id or not ts or not user_id or not reaction:
            return
        if user_id == self._bot_user_id:
            return
        await self.report_reaction(
            channel_id,
            f"{channel_id}:{ts}",
            sender_id=user_id,
            reaction=reaction,
            custom=False,
            added=added,
        )

    async def _handle_app_home_opened(self, event: dict[str, object]) -> None:
        """Someone opened the app in Slack. Publish the Home tab for them
        unless the view they already have is the current one; Slack sends that
        view with the event, and none until one has been published."""
        if event.get("tab") != "home":
            return
        user_id = str(event.get("user") or "")
        if not user_id:
            return
        shown = event.get("view")
        if (
            isinstance(shown, dict)
            and shown.get("private_metadata") == HOME_VIEW_VERSION
        ):
            return
        if self._web_client is None or not self._bot_user_id:
            logger.error(
                "Cannot publish the Slack Home tab for %s: the Slack client is "
                "not connected",
                user_id,
            )
            return
        prefix = (
            OFFICIAL_COMMAND_PREFIX if self._config.event_delivery == "webhook" else ""
        )
        try:
            await self._web_client.views_publish(
                user_id=user_id, view=home_view(self._bot_user_id, prefix)
            )
        except SlackApiError as exc:
            logger.error(
                "Could not publish the Slack Home tab for %s in workspace %s: %s",
                user_id,
                self._config.workspace_id,
                _slack_response_field(exc, "error") or exc,
            )

    def _is_own_post(self, message: dict[str, object]) -> bool:
        """Whether the bridge's own bot wrote `message` (loop prevention).
        Third-party apps' posts carry a `bot_id` too and are still bridged:
        only this bridge's bot, matched on user id or `bot_id`, is its own."""
        return bool(
            (self._bot_user_id and message.get("user") == self._bot_user_id)
            or (self._bot_id and message.get("bot_id") == self._bot_id)
        )

    async def _handle_message_changed(self, event: dict[str, object]) -> None:
        """A post changed in Slack. Slack reports a link unfurling, a file or a
        thread reply being added as a change too; only a change to its words is
        reported. A thread root deleted while it has replies stays as a
        `tombstone` and is reported as deleted."""
        channel_id = str(event.get("channel") or "")
        message = event.get("message")
        if not channel_id or not isinstance(message, dict) or not message.get("ts"):
            logger.warning(
                "Slack message_changed event without a channel or message, skipping"
            )
            return
        message_ref = f"{channel_id}:{message['ts']}"
        if message.get("subtype") == "tombstone":
            await self.report_message_deleted(channel_id, message_ref)
            return
        if self._is_own_post(message):
            return
        text = self._post_text(message)
        previous = event.get("previous_message")
        if isinstance(previous, dict) and self._post_text(previous) == text:
            return
        await self.report_message_edited(channel_id, message_ref, text)

    async def _handle_channel_renamed(self, event: dict[str, object]) -> None:
        channel_id = str(event.get("channel") or "")
        name = str(event.get("name") or "")
        if not channel_id or not name:
            logger.warning(
                "Slack rename event without a channel or a new name, skipping: %s",
                {key: event.get(key) for key in ("channel", "subtype", "ts")},
            )
            return
        self._channel_name_cache[channel_id] = name
        if self._on_channel_named is not None:
            await self._on_channel_named(
                channel_id, str(event.get("old_name") or ""), name
            )

    def listening(self) -> bool:
        """Whether Slack's events reach this adapter (`SupportsReadBack`): over
        its Socket Mode connection once that is open, or over HTTP, which a
        move between processes does not interrupt."""
        return self._config.event_delivery == "webhook" or self._socket_connected

    async def read_back(self, since: datetime, channel_ids: Collection[str]) -> int:
        """Hand on, in order, what was posted in these channels after `since`
        (`SupportsReadBack`). Slack sends an event nobody acknowledged again,
        but a minute later, so a post made while the bridge moved between
        processes would reach its room that late. Read back, it arrives now,
        and the copy Slack sends after is skipped as seen.

        What this does not reach still comes, with that copy: reading and
        handing on stop after `_READ_BACK_SECONDS` or when Slack rate-limits the
        reading, and replies are read only in threads whose root is among the
        posts read. Over HTTP a move interrupts nothing, so nothing is read.

        Posts the live path leaves out are left out here too (`_bridged`).
        What was handed on already is handed on again rather than skipped: it
        may be a live post waiting for this read-back, and a reply read back
        before it would lose its thread. A post or a command handed on twice is
        written once."""
        if self._config.event_delivery == "webhook":
            return 0
        client = self._require_web_client()
        oldest = since.timestamp()
        loop = asyncio.get_running_loop()
        reading_until = loop.time() + _READ_BACK_SECONDS
        handed = 0
        for channel_id in channel_ids:
            try:
                async with asyncio.timeout_at(reading_until):
                    said = await self._said_since(client, channel_id, oldest)
                    channel_type = (
                        await self._slack_channel_type(channel_id) if said else ""
                    )
            except TimeoutError:
                self._read_back_out_of_time()
                break
            except SlackApiError as e:
                if _rate_limit(e):
                    logger.warning(
                        "Slack rate-limited reading back channel %s; what was "
                        "posted in it and the channels after it comes when "
                        "Slack sends it again",
                        channel_id,
                    )
                    break
                logger.warning(
                    "Could not read back Slack channel %s: %s", channel_id, e
                )
                continue
            except Exception as e:
                logger.warning(
                    "Could not read back Slack channel %s: %s", channel_id, e
                )
                continue
            for message in said:
                if loop.time() >= reading_until:
                    self._read_back_out_of_time()
                    return handed
                event = {**message, "channel": channel_id, "channel_type": channel_type}
                if not self._bridged(event):
                    continue
                message_ts = str(event.get("ts", ""))
                try:
                    await self._deliver_message_event(
                        event, channel_id, message_ts, read_back=True
                    )
                except Exception:
                    logger.exception(
                        "Could not hand on Slack post %s read back from channel "
                        "%s; it comes when Slack sends it again",
                        message_ts,
                        channel_id,
                    )
                    continue
                # Seen once handed on and not before, so Slack's copy arriving
                # meanwhile is handed on as well, in case this fails.
                self._remember_seen(message_ts)
                handed += 1
        return handed

    def _read_back_out_of_time(self) -> None:
        logger.warning(
            "Stopped reading back Slack channels after %.0fs; what was posted "
            "and not handed on yet comes when Slack sends it again",
            _READ_BACK_SECONDS,
        )

    async def _said_since(
        self, client: AsyncWebClient, channel_id: str, oldest: float
    ) -> list[dict[str, Any]]:
        """A channel's posts after `oldest`, oldest first: its own, read newest
        first until older, and the replies in each thread those pages show was
        replied to since."""
        posts: dict[str, dict[str, Any]] = {}
        replied: list[str] = []
        cursor: str | None = None
        while True:
            page = await client.conversations_history(
                channel=channel_id, limit=_READ_BACK_PAGE, cursor=cursor
            )
            messages = page.get("messages") or []
            for message in messages:
                if _ts_value(message.get("ts")) > oldest:
                    posts[str(message["ts"])] = message
                if _ts_value(message.get("latest_reply")) > oldest:
                    replied.append(str(message["ts"]))
            cursor = (page.get("response_metadata") or {}).get("next_cursor") or None
            if (
                not messages
                or _ts_value(messages[-1].get("ts")) <= oldest
                or not page.get("has_more")
                or cursor is None
            ):
                break
        for root in replied:
            cursor = None
            while True:
                page = await client.conversations_replies(
                    channel=channel_id,
                    ts=root,
                    oldest=f"{oldest:.6f}",
                    limit=_READ_BACK_PAGE,
                    cursor=cursor,
                )
                for message in page.get("messages") or []:
                    if _ts_value(message.get("ts")) > oldest:
                        posts.setdefault(str(message["ts"]), message)
                cursor = (page.get("response_metadata") or {}).get(
                    "next_cursor"
                ) or None
                if not page.get("has_more") or cursor is None:
                    break
        return sorted(posts.values(), key=lambda message: _ts_value(message.get("ts")))

    async def _slack_channel_type(self, channel_id: str) -> str:
        """The channel's type as Slack's events name it (`_to_channel_type`),
        which a post read back does not carry. Its name comes with it."""
        known = self._channel_type_cache.get(channel_id)
        if known:
            return known
        result = await self._require_web_client().conversations_info(channel=channel_id)
        channel = result["channel"]
        name = channel.get("name") or channel.get("name_normalized")
        if name:
            self._channel_name_cache[channel_id] = name
        if channel.get("is_im"):
            kind = "im"
        elif channel.get("is_mpim"):
            kind = "mpim"
        elif channel.get("is_private") or channel.get("is_group"):
            kind = "group"
        else:
            kind = "channel"
        self._channel_type_cache[channel_id] = kind
        return kind

    def _bridged(self, event: dict[str, object]) -> bool:
        """Whether the bridge carries this post: not one of its own
        (`_is_own_post`), and of a kind it handles."""
        if self._is_own_post(event):
            return False
        subtype = event.get("subtype")
        return not subtype or subtype in self._ALLOWED_SUBTYPES

    def _remember_seen(self, message_ts: str) -> None:
        self._seen_ts[message_ts] = None
        self._seen_ts.move_to_end(message_ts)
        if len(self._seen_ts) > self._seen_ts_max:
            self._seen_ts.popitem(last=False)

    async def _handle_message_event(self, event: dict[str, object]) -> None:
        if not self._bridged(event):
            return

        channel_id = str(event.get("channel", ""))
        message_ts = str(event.get("ts", ""))
        if not channel_id or not message_ts:
            logger.warning("Slack message event missing channel or ts, skipping")
            return

        if message_ts in self._seen_ts:
            return
        self._remember_seen(message_ts)
        try:
            await self._deliver_message_event(event, channel_id, message_ts)
        except BaseException:
            # Not seen after all. An event whose handling raises within the
            # acknowledgement window is left unacknowledged
            # (`_handle_socket_event`), and the copy Slack sends comes back to
            # this adapter, since only the process holding the bridge has its
            # socket. Skipped as seen, the copy would be acknowledged and the
            # event lost. It writes only what this attempt did not
            # (`collaboration_core._post_source`).
            self._seen_ts.pop(message_ts, None)
            raise

    async def _deliver_message_event(
        self,
        event: dict[str, object],
        channel_id: str,
        message_ts: str,
        *,
        read_back: bool = False,
    ) -> None:
        """Route a post `_handle_message_event` or `read_back` let through to
        the command or message callback."""
        user_id = str(event.get("user", ""))
        text = self._post_text(event)
        slack_channel_type = str(event.get("channel_type", ""))
        channel_type = self._to_channel_type(slack_channel_type)

        if slack_channel_type:
            self._channel_type_cache[channel_id] = slack_channel_type
        else:
            logger.warning(
                "Slack message event missing channel_type for %s", channel_id
            )
        # A post read back can be older than one that has arrived live since,
        # and the channel's latest post is the one a reply threads under.
        latest = not read_back or _ts_value(message_ts) > _ts_value(
            self._last_user_message_ts.get(channel_id)
        )
        if latest:
            self._last_user_message_ts[channel_id] = message_ts

        # App/bot posts (e.g. Datadog) carry no `user`; their identity lives in
        # bot_id + bot_profile/username. Key the human actor on the stable bot_id and
        # name it from the app's profile.
        bot_id = str(event.get("bot_id", ""))
        if not user_id and bot_id:
            bot_profile = event.get("bot_profile") or {}
            bot_name = (
                (bot_profile.get("name") if isinstance(bot_profile, dict) else "")
                or str(event.get("username", ""))
                or bot_id
            )
            user_id = bot_id
            user = SlackUser(name=bot_name, display_name=bot_name)
        else:
            user = await self._resolve_user_name(user_id)
        channel_name = await self._resolve_channel_name(channel_id)

        # A reply inside a thread carries thread_ts pointing at the root post;
        # the root message itself either omits it or sets thread_ts == ts. Map
        # genuine replies to the composite ref the message map is keyed on.
        thread_ts = str(event.get("thread_ts", "")) or None
        root_id: str | None = None
        if thread_ts and thread_ts != message_ts:
            root_id = f"{channel_id}:{thread_ts}"
        # Remember the thread this message belongs to so the "thinking"
        # indicator can be posted into the same conversation.
        if latest:
            self._last_thread_ts[channel_id] = thread_ts or message_ts
            self._note_requester(
                channel_id,
                message_ts,
                thread_ts,
                user_id,
                bot_id,
                self._event_team(event, user_id),
            )
        message_ref = f"{channel_id}:{message_ts}"
        stripped = text.strip()
        if user_id and not bot_id:
            stripped = self._unwrap_code_span(stripped)
        if stripped.startswith("!") and self._on_command:
            parts = stripped.split(None, 1)
            command = parts[0].lstrip("!")
            args = self._translate_markup(parts[1].strip()) if len(parts) > 1 else ""
            await self._on_command(
                InboundCommand(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=user_id,
                    sender_name=user.name,
                    command=command,
                    args=args,
                    message_ref=message_ref,
                    root_id=root_id,
                    channel_name=channel_name,
                )
            )
            return

        if self._on_message:
            pending_files, attachment_failures = self._pending_files(
                event.get("files", []) or []  # type: ignore[arg-type]
            )
            self_mention = bool(self._bot_user_id) and f"<@{self._bot_user_id}>" in text
            await self._on_message(
                InboundMessage(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=user_id,
                    sender_name=user.name,
                    content=text,
                    message_ref=message_ref,
                    root_id=root_id,
                    channel_name=channel_name,
                    attachment_failures=attachment_failures,
                    pending_files=pending_files,
                    self_mention_token=self._bot_user_id if self_mention else None,
                    sender_is_app=bool(bot_id),
                )
            )

    async def _handle_slash_command(self, payload: dict[str, object]) -> None:
        """Translate a native Slack slash command into a Switch in-room command.

        A `/reset @agent` invocation is mapped 1:1 to the in-room `!reset @agent`
        command: the slash name IS the in-room command name, so it flows through
        the same command dispatcher as a typed `!`-command. Slack strips the
        leading `/`, so `/reset` arrives as `reset`. The official app's
        `/switch-reset` arrives as `reset` too.

        Slash commands are invisible to everyone and produce no channel post of
        their own, so we first post a visible "Running …" message (as the app)
        and route the command's result into *its* thread: the message ref is
        passed as the command's `message_ref`, so the bridged command event maps
        back to it and the result threads underneath rather than landing at the
        channel root.
        """
        typed = str(payload.get("command", "")).lstrip("/")
        command = in_room_command(typed)
        channel_id = str(payload.get("channel_id", ""))
        if not command or not channel_id:
            return
        try:
            await self._run_slash_command(payload)
        except Exception as error:
            # Slack never sends a slash command again, so one that fails here
            # is otherwise answered with nothing at all.
            logger.error(
                "Could not act on /%s from %s in %s: %s",
                typed,
                payload.get("user_id", ""),
                channel_id,
                failure_without_message(error),
            )
            response_url = str(payload.get("response_url", ""))
            if response_url:
                await self._answer_by_response_url(
                    response_url,
                    could_not_process({"event_delivery": self._config.event_delivery}),
                )

    async def _run_slash_command(self, payload: dict[str, object]) -> None:
        """Run a slash command (`_handle_slash_command`)."""
        typed = str(payload.get("command", "")).lstrip("/")
        command = in_room_command(typed)
        text = str(payload.get("text", ""))
        channel_id = str(payload.get("channel_id", ""))
        user_id = str(payload.get("user_id", ""))

        user = await self._resolve_user_name(user_id)
        channel_name = str(payload.get("channel_name", "")) or None

        # Slack encodes @mentions in command arguments as `<@U…>`; normalise
        # them to `@name` so the command dispatcher's first `@` token resolves
        # to the target agent or role.
        args = self._translate_markup(text)

        try:
            channel_type = await self.get_channel_type(channel_id)
        except SlackApiError as e:
            logger.warning(
                "Failed to resolve channel type for slash command in %s: %s",
                channel_id,
                e,
            )
            channel_type = "channel_public"

        if command in ACCOUNT_COMMANDS:
            # Answered to the sender alone through `response_url`, wherever it
            # was run. A visible "Running" post would show a link code to the
            # channel, and fails outright where the app is not a member.
            if self._on_command:
                inbound = InboundCommand(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=user_id,
                    sender_name=user.name,
                    command=command,
                    args=args,
                    channel_name=channel_name,
                    reply_ref=str(payload.get("response_url", "")) or None,
                    only_this_app=True,
                )
                await self._on_command(inbound)
            return

        # Post the visible "Running …" message as the app and use it as the
        # thread root for the command's result. If it fails to post, fall back
        # to a root-level result (message_ref=None) rather than dropping the
        # command.
        shown = f"/{typed}" + (f" {text}" if text else "")
        try:
            running_ref = await self.admin_message(
                channel_id, f"⚙️ Running `{shown}` — result will appear in this thread."
            )
        except SlackApiError as error:
            if error.response.get("error") not in _APP_NOT_IN_CHANNEL_CODES:
                raise
            logger.info(
                "/%s from %s in %s, a channel the Slack app is not in",
                typed,
                user_id,
                channel_id,
            )
            response_url = str(payload.get("response_url", ""))
            if response_url:
                app = (
                    self.render_app_mention(self._bot_user_id)
                    if self._bot_user_id
                    else "the Switch app"
                )
                fallback = f"!{command} {args}".rstrip()
                await self._answer_by_response_url(
                    response_url,
                    f"Add {app} to this channel to use /{typed} here. If "
                    f"another Switch app is in it, type `{fallback}` instead: "
                    f"Slack sends /{typed} to the Switch app installed most "
                    "recently, which may not be the one in this channel.",
                )
            return

        if self._on_command:
            await self._on_command(
                InboundCommand(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=user_id,
                    sender_name=user.name,
                    command=command,
                    args=args,
                    message_ref=running_ref,
                    channel_name=channel_name,
                    only_this_app=True,
                )
            )

    @staticmethod
    def _to_channel_type(slack_type: str) -> ChannelType:
        if slack_type in ("im", "mpim"):
            return "lobby"
        if slack_type == "group":
            return "channel_private"
        if slack_type == "channel":
            return "channel_public"
        logger.warning(
            "Unknown Slack channel type '%s', defaulting to channel_public", slack_type
        )
        return "channel_public"

    # ── Attachments ──────────────────────────────────────────────────────────

    def _pending_files(
        self, files: list[dict[str, object]]
    ) -> tuple[list[PendingFile], list[AttachmentFailure]]:
        """The files of a Slack message's `files`, whatever the type, for the
        bridge to download once it has admitted the message
        (`download_inbound_file`). A file Slack gives no download URL for is
        reported as a failure so the bridge can disclose it in the room."""
        pending: list[PendingFile] = []
        failures: list[AttachmentFailure] = []
        for file in files:
            mimetype = str(file.get("mimetype", "")) or "application/octet-stream"
            filename = str(file.get("name") or file.get("id") or "file")
            url = str(file.get("url_private_download") or file.get("url_private") or "")
            if not url:
                logger.warning(
                    "Slack attachment %s has no download url", file.get("id", "?")
                )
                failures.append(
                    AttachmentFailure(
                        filename=filename, reason="no download url from Slack"
                    )
                )
                continue
            size = file.get("size")
            pending.append(
                PendingFile(
                    filename=filename,
                    mimetype=mimetype,
                    size=size if isinstance(size, int) else None,
                    source=url,
                )
            )
        return pending, failures

    async def download_inbound_file(self, file: PendingFile) -> Attachment:
        """Fetch a Slack private file URL with the bot token, a chunk at a
        time, stopping at the size limit.

        Refuses any host but Slack's own: the request carries the bot token,
        and the URL is read out of an event rather than built here.
        """
        url = file.source
        _validate_slack_file_url(url)
        async with (
            httpx.AsyncClient(follow_redirects=False) as client,
            client.stream(
                "GET",
                url,
                headers={"Authorization": f"Bearer {self._config.bot_token}"},
            ) as resp,
        ):
            resp.raise_for_status()
            data = await read_capped(resp.aiter_bytes(), self._max_attachment_bytes)
        return Attachment(filename=file.filename, mimetype=file.mimetype, data=data)

    # ── User resolution ──────────────────────────────────────────────────────

    def _post_text(self, message: dict[str, object]) -> str:
        """A post's words as `InboundMessage.content` carries them."""
        text = str(message.get("text", ""))
        if not text.strip():
            # App posts (e.g. Datadog) often carry no top-level text — the body
            # lives in Block Kit blocks or legacy attachments.
            text = self._extract_rich_text(message)
        shared = self._shared_messages_text(message)
        if not shared:
            return text
        return f"{text}\n\n{shared}" if text.strip() else shared

    @staticmethod
    def _shared_messages_text(message: dict[str, object]) -> str:
        """The messages a post forwards, each quoted under who wrote it.

        Slack carries a forward as an `is_share` entry in the legacy
        `attachments`, beside whatever the person typed with it — and they
        always type something when forwarding to an agent, since that takes an
        @-mention. So the forward is added to the post's text, not read only
        when the text is empty."""
        attachments = message.get("attachments")
        if not isinstance(attachments, list):
            return ""
        quoted: list[str] = []
        for att in attachments:
            if not isinstance(att, dict) or not att.get("is_share"):
                continue
            body = str(att.get("text") or att.get("fallback") or "").strip()
            if not body:
                continue
            author = str(att.get("author_name") or "").strip() or "someone"
            link = str(att.get("from_url") or "").strip()
            source = f"<{link}|{author}>" if link else author
            lines = [f"Forwarded message from {source}:", *body.splitlines()]
            quoted.append("\n".join(f"> {line}" if line else ">" for line in lines))
        return "\n\n".join(quoted)

    def _extract_rich_text(self, event: dict[str, object]) -> str:
        """Recover the readable body of an app post that has no top-level text.

        Slack apps put content in Block Kit `blocks` (preferred) or legacy
        `attachments`. Pull the human-readable strings out of both and join
        them into a single markdown-ish block."""

        def _blocks_text(blocks: object) -> list[str]:
            out: list[str] = []
            if not isinstance(blocks, list):
                return out
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype in ("section", "header"):
                    field = block.get("text")
                    if isinstance(field, dict) and field.get("text"):
                        out.append(str(field["text"]))
                    fields = block.get("fields")
                    if isinstance(fields, list):
                        for f in fields:
                            if isinstance(f, dict) and f.get("text"):
                                out.append(str(f["text"]))
                elif btype == "rich_text":
                    out.extend(_rich_text_elements(block.get("elements")))
            return out

        def _rich_text_elements(elements: object) -> list[str]:
            out: list[str] = []
            if not isinstance(elements, list):
                return out
            for el in elements:
                if not isinstance(el, dict):
                    continue
                if el.get("text"):
                    out.append(str(el["text"]))
                if "elements" in el:
                    out.extend(_rich_text_elements(el.get("elements")))
            return out

        parts = _blocks_text(event.get("blocks"))
        if not parts:
            attachments = event.get("attachments")
            if isinstance(attachments, list):
                for att in attachments:
                    if not isinstance(att, dict) or att.get("is_share"):
                        continue
                    pretext = att.get("pretext")
                    if pretext:
                        parts.append(str(pretext))
                    title = att.get("title")
                    if title:
                        link = att.get("title_link")
                        # Emit Slack link syntax so translate_inbound renders it
                        # as a markdown link (the title is clickable in Slack).
                        parts.append(f"<{link}|{title}>" if link else str(title))
                    body = att.get("text") or att.get("fallback")
                    if body:
                        parts.append(str(body))

        return "\n".join(p.strip() for p in parts if str(p).strip())

    def account_search_hint(self) -> str:
        """Email matches only when the app may read addresses, which an app
        made from Switch's manifest may not."""
        if self._granted_scopes is not None and "users:read.email" in (
            self._granted_scopes
        ):
            return "Your name, handle or email"
        return "Your name or handle"

    async def search_directory_users(self, query: str) -> list[DirectoryUser]:
        """Find workspace members by handle, real name or email.

        Slack has no server-side user search, so this pages `users.list` and
        filters locally, with spaces ignored on both sides so "M M" finds
        "MM" and the other way round. Deactivated accounts and bots are
        dropped — a bot is not a person who can own an agent. `email` is only
        present when the app holds the `users:read.email` scope; without it
        the field is simply absent rather than the search failing.
        """
        if not self._web_client:
            raise RuntimeError("Slack adapter is not started")

        needle = _spaceless(query)
        if not needle:
            return []

        matches: list[DirectoryUser] = []
        # Someone in several of an org-wide install's workspaces is listed in
        # each, under the one id they have across the org.
        found: set[str] = set()
        for team_id in await self._listing_teams():
            await self._search_directory_team(needle, team_id, matches, found)
        matches.sort(key=lambda u: u.display_name.lower())
        return matches

    async def _search_directory_team(
        self,
        needle: str,
        team_id: str | None,
        matches: list[DirectoryUser],
        found: set[str],
    ) -> None:
        """`search_directory_users` in one workspace: the token's own when
        `team_id` is None."""
        assert self._web_client is not None
        cursor: str | None = None
        while True:
            try:
                result = await self._web_client.users_list(
                    limit=200, cursor=cursor or None, team_id=team_id
                )
            except SlackApiError as e:
                raise RuntimeError(f"Slack user directory lookup failed: {e}") from e

            members: list[dict[str, Any]] = result.get("members") or []
            for member in members:
                if member.get("deleted") or member.get("is_bot"):
                    continue
                if member.get("id") == "USLACKBOT":
                    continue
                if str(member.get("id")) in found:
                    continue
                profile: dict[str, Any] = member.get("profile") or {}
                handle = member.get("name", "") or ""
                real_name = profile.get("real_name", "") or member.get("real_name", "")
                display_name = profile.get("display_name", "") or real_name or handle
                email = profile.get("email") or None
                if not any(
                    needle in _spaceless(part)
                    for part in (handle, real_name, display_name, email or "")
                    if part
                ):
                    continue
                found.add(str(member.get("id")))
                matches.append(
                    DirectoryUser(
                        external_user_id=str(member.get("id")),
                        username=handle or str(member.get("id")),
                        display_name=display_name or handle,
                        email=email,
                    )
                )

            metadata: dict[str, Any] = result.get("response_metadata") or {}
            cursor = metadata.get("next_cursor")
            if not cursor:
                return

    async def _resolve_user_name(self, slack_user_id: str) -> SlackUser:
        cached = self._user_cache.get(slack_user_id)
        if cached:
            return cached

        if not self._web_client:
            return SlackUser(name=slack_user_id, display_name=slack_user_id)

        try:
            result = await self._web_client.users_info(user=slack_user_id)
            user = result["user"]
            name = user.get("name", slack_user_id)
            display_name = (
                user.get("profile", {}).get("display_name", "")
                or user.get("real_name", "")
                or name
            )
            resolved = SlackUser(name=name, display_name=display_name)
            self._user_cache[slack_user_id] = resolved
            if user.get("team_id"):
                self._user_teams[slack_user_id] = str(user["team_id"])
            self._remember_mention_target(name, slack_user_id)
            return resolved
        except SlackApiError as e:
            logger.warning("Failed to resolve Slack user %s: %s", slack_user_id, e)
            return SlackUser(name=slack_user_id, display_name=slack_user_id)

    async def _resolve_channel_name(self, channel_id: str) -> str | None:
        cached = self._channel_name_cache.get(channel_id)
        if cached:
            return cached

        if not self._web_client:
            raise RuntimeError("Cannot resolve channel name: adapter not started")

        try:
            result = await self._web_client.conversations_info(channel=channel_id)
            channel = result["channel"]
            name: str | None = channel.get("name") or channel.get("name_normalized")
            if name:
                self._channel_name_cache[channel_id] = name
            return name
        except SlackApiError as e:
            logger.warning("Failed to resolve Slack channel %s: %s", channel_id, e)
            return None

    # ── Mention translation ──────────────────────────────────────────────────

    def _translate_mentions_to_markdown(self, message: str) -> str:
        def _replace_mention(match: re.Match[str]) -> str:
            slack_user_id = match.group(1)
            cached = self._user_cache.get(slack_user_id)
            if cached:
                return f"@{cached.name}"
            return f"@{slack_user_id}"

        # Slack encodes a user mention as `<@U123>`, and — when a slash
        # command escapes its text — as `<@U123|username>`. Accept the optional
        # `|label` so escaped slash-command mentions (including the bridge bot's
        # own id, used as its room alias) resolve the same as message mentions.
        # `U…` ids, and `W…` ones on an Enterprise Grid org.
        message = re.sub(r"<@([UW][A-Z0-9]+)(?:\|[^>]+)?>", _replace_mention, message)
        return self._translate_usergroup_mentions(message)

    def _translate_usergroup_mentions(self, message: str) -> str:
        """Rewrite a user group mention to the plain `@agent-name` text.

        An agent's group is how its name reaches the composer's autocomplete,
        so a user picking it from the `@` menu sends `<!subteam^S123>` rather
        than the typed name. Resolving it back to the agent's name is what lets
        the rest of Switch treat it as an ordinary mention — the addressing
        layer downstream matches on the name, and knows nothing about Slack.

        The id maps to the agent name we stored on the group, not to the handle,
        so an agent whose name had to be folded to make a legal handle still
        resolves to its real name. Groups we do not know are left untouched: a
        workspace's own group is not an agent, and rewriting it would invent a
        mention of someone who does not exist.

        An id this workspace never minted may still be an agent's. On an
        Enterprise Grid org the composer offers a sibling workspace's group, so
        the mention arrives here naming a group only that bridge knows —
        consulting the shared directory is what keeps the agent addressable
        from either side of the org.
        """

        def _replace(match: re.Match[str]) -> str:
            group_id = match.group(1)
            agent_name = self._agent_group_names.get(
                group_id
            ) or self.agent_group_directory.resolve(self._directory_tenant(), group_id)
            if agent_name:
                return f"@{agent_name}"
            label = match.group(2)
            if label:
                return label.lstrip("|")
            # Not an agent's group, or one we have not adopted yet. Its handle
            # still reads as a mention, where the raw tag is just broken output
            # in the room — and if the handle is an agent's name, the ordinary
            # text matching downstream picks it up anyway.
            handle = self._group_handles.get(group_id)
            return f"@{handle}" if handle else match.group(0)

        # `<!subteam^S123>` is the documented form; the `|@handle` variant is
        # what Slack actually sends on some paths, so accept both.
        return re.sub(r"<!subteam\^([A-Z0-9]+)(\|[^>]*)?>", _replace, message)

    # ── Markdown → mrkdwn ────────────────────────────────────────────────────

    @staticmethod
    def _markdown_to_mrkdwn(text: str) -> str:
        code_blocks: list[str] = []

        def _save_code(m: re.Match[str]) -> str:
            code_blocks.append(m.group(0))
            return f"\x00CODE{len(code_blocks) - 1}\x00"

        text = re.sub(r"```.*?```", _save_code, text, flags=re.DOTALL)

        text = re.sub(r"^(\s*)[*+]\s", r"\1• ", text, flags=re.MULTILINE)

        def _convert_heading(m: re.Match[str]) -> str:
            content = re.sub(r"\*\*(.+?)\*\*", r"\1", m.group(1))
            return f"*{content}*"

        text = re.sub(r"^#{1,6}\s+(.+)$", _convert_heading, text, flags=re.MULTILINE)
        text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
        text = re.sub(r"~~(.+?)~~", r"~\1~", text)
        text = re.sub(rf"!\[([^\]]*)\]\(({_LINK_DESTINATION})\)", r"<\2|\1>", text)
        text = re.sub(rf"\[([^\]]+)\]\(({_LINK_DESTINATION})\)", r"<\2|\1>", text)
        text = re.sub(r"^[-*_]{3,}\s*$", "───", text, flags=re.MULTILINE)

        for i, block in enumerate(code_blocks):
            text = text.replace(f"\x00CODE{i}\x00", block)

        return text

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _parse_message_ref(message_ref: str) -> tuple[str, str]:
        parts = message_ref.split(":", 1)
        if len(parts) != 2:
            logger.error("Invalid Slack message ref format: %s", message_ref)
            return "", ""
        return parts[0], parts[1]

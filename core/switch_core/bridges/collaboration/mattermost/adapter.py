from __future__ import annotations

import asyncio
import functools
import io
import json
import logging
import re
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import SplitResult, quote, urlsplit

import httpx
import requests as sync_requests
from mattermostdriver import Driver
from mattermostdriver.exceptions import (
    ContentTooLarge,
    FeatureDisabled,
    InvalidOrMissingParameters,
    MethodNotAllowed,
    NoAccessTokenProvided,
    NotEnoughPermissions,
    ResourceNotFound,
)
from pydantic import field_validator
from websockets.asyncio.client import ClientConnection

from switch_core.agent_display_name import ZERO_WIDTH_SPACE
from switch_core.bridges.collaboration.adapter import (
    ActivityMark,
    ActivitySnapshot,
    AgentIdentity,
    AgentIdentityConflict,
    CardRejectedError,
    MessagePartlySent,
    PlatformAdapter,
    RefusalKind,
    RemovalFailed,
    RequestCard,
    RichContent,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.inbound_files import too_large
from switch_core.bridges.collaboration.ingress import (
    CallbackEndpoint,
    CallbackRefused,
)
from switch_core.bridges.collaboration.mattermost.callback import (
    MAX_BUTTON_LABEL,
    ActivityPress,
    CardPress,
    InterruptPress,
    activity_action,
    answer_actions,
    card_action,
    interrupt_action,
    prompt_actions,
    read_press,
)
from switch_core.bridges.collaboration.mattermost.http_client import (
    NoRedirectClient,
    refusals_expected,
)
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
    InboundUserJoin,
    InboundUserLeave,
    OutboundAttachment,
    PendingFile,
    PrivateNoticeDelivery,
    RetireOutcome,
    error_kind_for_status,
)
from switch_core.bridges.collaboration.session.renderers import (
    INTERRUPT_ACTION,
    INTERRUPT_QUEUED_NOTE,
    Drawn,
    offered_controls,
    position_action,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    ACTIVITY_AUDIENCE_UNKNOWN,
    ACTIVITY_FAILED,
    ACTIVITY_GONE,
    ACTIVITY_NOT_A_MEMBER,
    activity_log,
    render_request,
    turn_status,
)
from switch_core.outbound import (
    OutboundPolicy,
    OutboundURLRefused,
    guarded_async_client,
)
from switch_core.sessions.contract import TURN_ENDED
from switch_core.ui_spec import (
    ActionsProps,
    ButtonProps,
    CardProps,
    ChartProps,
    DividerProps,
    FieldProps,
    FieldsProps,
    ImageProps,
    LinkButtonProps,
    PieChart,
    TableProps,
    TextProps,
    UISpec,
    button_action,
    card_buttons,
    to_text,
)

logger = logging.getLogger(__name__)

# Ceiling on a bot icon Switch downloads before re-uploading it to Mattermost.
# Generously above any real avatar; it exists so a hostile or broken URL cannot
# stream unbounded data into memory.
_MAX_BOT_ICON_BYTES = 5 * 1024 * 1024

# Every request to Mattermost gives up after this long. The driver's default is
# to wait for ever, so a server that accepts the connection and never answers
# would hold the call, and anything waiting on it, indefinitely.
_MM_REQUEST_TIMEOUT_SECONDS = 10.0
# How long a bot socket's closing handshake may take before the connection is
# dropped: it runs on the socket's own thread, between one connection and the
# next.
_MM_SOCKET_CLOSE_TIMEOUT_SECONDS = 2.0

# How long a directory search made while the adapter is still connecting waits
# for it. A bridge is searched as soon as it is registered (the gateway's
# directory dialog, the setup scripts), and connecting is a log-in and two
# reads, so it is normally under a second.
_CONNECT_WAIT_SECONDS = 15.0

# How long a send for an agent found to have no bot posts without looking for
# one again: the lookup pages through every bot on the server.
_NO_BOT_RECHECK_SECONDS = 30.0

# How often, and how far apart, a bot another process just created is looked
# for after Mattermost refused to create it again: about two seconds in all.
_CREATED_BOT_LOOKUPS = 10
_CREATED_BOT_LOOKUP_PAUSE_SECONDS = 0.2

# Mattermost channel types a bot can be *added* to: open and private channels.
# Membership of a DM ("D") or group DM ("G") is a property of the conversation
# existing rather than of anyone joining, so Mattermost raises no `user_added`
# for them and they must not be adopted from a membership sweep either — a DM
# becomes a room when someone actually writes in it.
_JOINABLE_MM_CHANNEL_TYPES = frozenset({"O", "P"})

# The channels Mattermost puts every account it adds to a team in, agents' bots
# included, by the names it gives them. Being in one is not anyone's choice, so
# it bridges nothing until a room is connected to the channel, whether or not
# the bot is still in it. Off-Topic can be left; Town Square cannot, by anyone
# but a guest, so every bot stays in it.
_TOWN_SQUARE = "town-square"
_TEAM_DEFAULT_CHANNELS = frozenset({_TOWN_SQUARE, "off-topic"})

# What the Switch bot's own socket is kept under in `_ws_stops`, beside the
# agents' bots' sockets, which are kept under the agents' names. It has spaces
# in it, which no agent's name has.
_SWITCH_BOT_SOCKET = "switch-admin (Switch's own bot)"

# The most Mattermost returns per page of a user's access tokens.
_TOKEN_PAGE_SIZE = 200

# Emoji marking the message an agent is currently working on.
_REACTION: dict[ActivityMark, str] = {
    "working": "eyes",
    "queued": "hourglass_flowing_sand",
}

# The post property carrying a publication's recovery marker. Props are part of
# the post but not part of what anyone reads, which is exactly what this needs
# to be: a marker in the message body would be visible clutter, and a marker
# held only on this side is lost the moment a post's response is — which is the
# one case it exists for. `patch_post` leaves props it is not given alone, so
# editing the status in place cannot drop it.
_PUBLICATION_PROP = "switch_publication"

# Where a post's buttons live. Mattermost carries interactive actions inside a
# message attachment in the post's props, and keeps each action's `integration`
# — the callback URL and its context — server-side, never serialising it to a
# client.
_ATTACHMENTS_PROP = "attachments"

# Mattermost's `PostPropsMaxUserRunes`: the JSON of a post's props, in runes,
# less the room the server keeps for its own additions.
_MAX_PROPS = 760_000

# What Mattermost answers a post it did not create with: each a 4xx, so the
# post was not made and its text may be sent instead.
_MATTERMOST_REFUSALS = (
    InvalidOrMissingParameters,
    NoAccessTokenProvided,
    NotEnoughPermissions,
    ResourceNotFound,
    MethodNotAllowed,
    ContentTooLarge,
)

# How many posts a read-back asks Mattermost for at a time, newest first.
_READ_BACK_PAGE = 200

# Failed connections in a row after which a bridge's read-back stops waiting
# for that bot's socket (`listening`): a bot that cannot connect would
# otherwise hold it up, and every live post with it.
_GIVE_UP_LISTENING_AFTER = 3


def _posts_since(driver: Any, channel_id: str, since_ms: int) -> list[dict[str, Any]]:
    """The posts made in the channel after `since_ms` and not deleted, read a
    page at a time from the newest back. Paged rather than asked with
    `since`, which caps at a thousand and counts edits too."""
    found: list[dict[str, Any]] = []
    page = 0
    while True:
        answer = dict(
            driver.posts.get_posts_for_channel(
                channel_id, params={"page": page, "per_page": _READ_BACK_PAGE}
            )
        )
        posts = answer.get("posts") or {}
        newest_first = [posts[post_id] for post_id in answer.get("order") or []]
        for post in newest_first:
            if int(post.get("create_at") or 0) <= since_ms:
                return found
            if not post.get("delete_at"):
                found.append(post)
        if len(newest_first) < _READ_BACK_PAGE:
            return found
        page += 1


# How far an attachment has got, in the order Mattermost draws its parts. A
# part that would draw above one already there goes in a new attachment.
_TITLE, _TEXT, _FIELDS, _IMAGE, _ACTIONS, _CLOSED = range(6)
_TABLE_ALIGN = {"left": ":---", "center": ":---:", "right": "---:"}

# How far before the recorded reservation time to start looking for a post that
# may or may not exist. Covers ordinary clock skew between Switch and the
# Mattermost server without widening the search into unrelated history.
_RECOVERY_SKEW_MS = 60_000

# Mattermost's own default `MaxPostSize`. Servers can raise it to 16383, and a
# message cut to fit the default is a message that fits everywhere. It is also
# what a message is split at when the server will not say its own limit.
_MAX_POST = 4000

# Ends an edited post whose text did not fit and whose remainder could not be
# posted after it.
_EDIT_CUT_SHORT = (
    "_(Cut short: the rest of this edit is longer than Mattermost accepts in "
    "one post and could not be posted after it.)_"
)

# How many reply-to-thread-root resolutions one bridge remembers. Forgetting one
# costs a refused post and a lookup the next time that reply is threaded under.
_MAX_THREAD_ROOTS = 1024

# The values of `TeamSettings.TeammateNameDisplay` under which Mattermost puts
# a bot's display name in the post header. Under any other value — including
# the server default, "username" — the display name is stored and never shown.
_NAME_DISPLAY_SHOWS_LABEL = frozenset({"full_name", "nickname_full_name"})

# The errors that mean Mattermost read the request and refused it. `mattermostdriver`
# maps these statuses to named exceptions; every one of them says the post does
# not exist and sending it again unchanged would be refused again.
#
# Everything else — a timeout, a dropped connection, a 5xx — leaves it unknown
# whether the post is on the server with only its response lost, and that is a
# different answer entirely: see `_as_rich_failure`.
_DEFINITE_REFUSALS = (
    InvalidOrMissingParameters,
    NoAccessTokenProvided,
    NotEnoughPermissions,
    ResourceNotFound,
    MethodNotAllowed,
    ContentTooLarge,
    FeatureDisabled,
)

# Refusals that sending the same post again will not change.
_REFUSED_FOR_GOOD = (MethodNotAllowed, ContentTooLarge)

# Refusals that are usually final but can clear on their own: a 400 for a file
# id not ready yet, a 403 for a bot not yet added to the channel, a 404 for a
# post or channel not visible yet. A 401 is neither: a bot's session can be
# signed in again, so it is left to retry with the server errors.
_REFUSED_FOR_NOW = (InvalidOrMissingParameters, NotEnoughPermissions, ResourceNotFound)
_STATUS_REFUSED_FOR_GOOD = frozenset({405, 413})
_STATUS_TRANSIENT = frozenset({401, 408, 429})

# How long to wait after a rate limit that names no interval of its own.
# Matches the Slack adapter's fallback, for the same reason: long enough not to
# walk straight back into the limit, short enough that a live turn still moves.
_THROTTLE_FALLBACK_SECONDS = 30.0


def _throttle_delay(error: Exception) -> float | None:
    """Seconds Mattermost asked us to wait, or None if it did not ask.

    `mattermostdriver` has no exception for 429, so the underlying
    `requests.HTTPError` arrives with its response still attached — which is
    what carries the interval.
    """
    response = getattr(error, "response", None)
    if response is None or getattr(response, "status_code", None) != 429:
        return None
    headers = getattr(response, "headers", None) or {}
    try:
        return max(0.0, float(headers.get("Retry-After", "")))
    except (TypeError, ValueError):
        return _THROTTLE_FALLBACK_SECONDS


def _as_rich_failure(
    error: Exception, *, description: str, text: str
) -> RichContentFailed | None:
    """What a publication should make of a Mattermost error, or nothing.

    `None` means the outcome is unknown and the caller must let the error
    propagate: a post whose response was lost may be sitting in the channel,
    and `RichContentFailed` would have the caller drop its reservation and
    post a second copy of something a reader is meant to see once. The
    reservation survives instead, and `find_request_card` settles it.

    Only a server that understood the request and refused it becomes
    `RichContentFailed`, and only one asking us to slow down becomes
    `RichContentThrottled`.
    """
    retry_after = _throttle_delay(error)
    if retry_after is not None:
        return RichContentThrottled(retry_after=retry_after, text=text)
    if isinstance(error, _DEFINITE_REFUSALS):
        return RichContentFailed(f"{description}: {error}", text=text)
    return None


@dataclass(frozen=True)
class _Rendered:
    """A card drawn for Mattermost, and the same card drawn for anywhere else.

    `text` and `actions` go together on the post: where buttons carry the
    options the body stops listing them, so neither half is complete alone.
    `plain` is the drawing that needs no buttons, and it is what a failure is
    reported with — a payload the caller forwards as an ordinary message,
    which would otherwise ask for a choice it had stopped printing.
    """

    text: str
    actions: list[dict[str, Any]]
    plain: str


def _server_url(value: str) -> SplitResult:
    """`url` as the driver reads it (`_create_driver`): no scheme means http."""
    value = value.strip()
    return urlsplit(value if "://" in value else f"http://{value}")


# The port `_create_driver` connects to when the URL names none — not 80 for
# http, but Mattermost's own.
_DRIVER_DEFAULT_PORTS = {"http": 8065, "https": 443}


def _api_base_url(value: str) -> str:
    """The REST API under `url`, on the port the driver would connect to."""
    url = _server_url(value)
    scheme = url.scheme.lower()
    host = url.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = url.port or _DRIVER_DEFAULT_PORTS[scheme]
    return f"{scheme}://{host}:{port}/api/v4"


def _mattermost_error(response: httpx.Response) -> str:
    """Mattermost's own message for a refused request, or its status."""
    try:
        body = response.json()
    except ValueError:
        body = None
    message = body.get("message") if isinstance(body, dict) else None
    return str(message) if message else f"HTTP {response.status_code}"


class MattermostConnectionConfig(BridgeConnectionConfig):
    url: str
    admin_user: str
    admin_password: str
    team_name: str
    # User-facing base URL of the Mattermost server, when it differs from `url`
    # (which is the internal URL Switch connects to — e.g. a private/tailnet
    # address). Used for the channel deeplink so the link works in the user's
    # desktop client. Falls back to `url` when unset.
    public_url: str | None = None
    # Human account to add to every channel this bridge creates. A bundled
    # Mattermost has exactly one human, and a room created by an agent names no
    # users — without this they would never be a member of a private channel and
    # could not read the room at all. Unset for bridges where membership is
    # managed on the platform.
    default_member: str | None = None
    # Verify the Mattermost server's TLS certificate. Defaults to True so admin
    # credentials and bot tokens are never sent over an unverified https
    # connection. Set False only for a self-signed internal CA you trust.
    verify_tls: bool = True
    # Base URL (scheme + host, no path) the *Mattermost server* reaches
    # Switch's callback listener on, for the button presses Mattermost delivers
    # by HTTP. Not `url` reversed and not `gateway_public_url`: this is a
    # separate port from the agent API, and the route between the two servers
    # is frequently nothing like the route a browser takes — a container alias
    # on a shared network, or an ingress hostname that only exists inside the
    # cluster. Unset means Switch has no address to give Mattermost, so cards
    # carry no buttons and stay answerable by typing.
    callback_base_url: str | None = None

    @field_validator("url")
    @classmethod
    def _url_names_a_server(cls, value: str) -> str:
        """`url` is what the bridge's claim on a team is worked out from, so
        it is checked here rather than failing deep inside that."""
        parts = _server_url(value)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            raise ValueError("url must be an http(s) URL naming the server")
        try:
            parts.port
        except ValueError as exc:
            raise ValueError(f"url has an invalid port: {exc}") from exc
        return value


# A refusal being collected for the person who pressed, if a press is what we
# are in the middle of. Mattermost has one chance to say something privately —
# the `ephemeral_text` on the response to the callback — so a notice raised
# while the answer is being judged has to be caught here and carried back out
# rather than posted where the channel would read it.
_PRESS_NOTICE: ContextVar[list[str] | None] = ContextVar(
    "switch_mattermost_press_notice", default=None
)


def _defuse_at(text: str) -> str:
    """Card text that mentions nobody: Mattermost resolves `@user` and
    `@channel` in attachment text, fields and pretext as in a message."""
    return text.replace("@", "@" + ZERO_WIDTH_SPACE)


def _direct_notice(rendered: str) -> str:
    """An admin notice as posted in a 1:1 DM, which cannot admit a third bot:
    the agent bot that owns the DM posts it, marked so it reads as a system
    notice rather than the agent's own voice."""
    return f"_Switch:_ {rendered}"


def _md_url(url: str) -> str:
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _md_table(rows: list[list[str]], align: Sequence[str] | None) -> str:
    head, *body = rows
    rule = [_TABLE_ALIGN[a] for a in align] if align else ["---"] * len(head)
    return "\n".join("| " + " | ".join(row) + " |" for row in [head, rule, *body])


def _ephemeral(text: str) -> dict[str, Any]:
    """A callback reply Mattermost shows to the presser and to nobody else.

    `skip_slack_parsing` because what is in here is already Mattermost
    markdown, written by the neutral renderer. Without it the server runs the
    text through its Slack-to-Mattermost conversion first, which is a second
    pass of markup rules over something that has already been marked up — and
    the one case where that is visibly wrong is a log line whose emphasis comes
    back doubled.
    """
    return {"ephemeral_text": text, "skip_slack_parsing": True}


class _BotSocketConnection(ClientConnection):
    """A bot socket's `websockets` connection, remembered so `_close_loop` can
    close it: mattermostdriver holds it in a local variable and leaves it open
    when its loop stops, so its transport and file descriptor would otherwise
    last until the garbage collector found them."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        _BOT_SOCKET_CONNECTIONS.add(self)


_BOT_SOCKET_CONNECTIONS: weakref.WeakSet[_BotSocketConnection] = weakref.WeakSet()


def _close_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Close the connections opened on `loop`, cancel what is still running on
    it, then close it.

    A socket's `websockets` connection runs a keepalive task beside it that
    outlives the socket's own coroutine. A loop dropped with that task still
    pending is reported as "Task was destroyed but it is pending!" whenever it
    is collected, at ERROR, in the middle of whatever the server is doing.
    """
    connections = [c for c in list(_BOT_SOCKET_CONNECTIONS) if c.loop is loop]
    if connections:
        loop.run_until_complete(
            asyncio.gather(*(c.close() for c in connections), return_exceptions=True)
        )
    pending = asyncio.all_tasks(loop)
    for task in pending:
        task.cancel()
    if pending:
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
    loop.run_until_complete(loop.shutdown_asyncgens())
    loop.close()
    asyncio.set_event_loop(None)


# The id a webhook's posts are filed under: the integration, never the person
# who created it, whose user id Mattermost puts on the post. See `_ws_handler`.
_WEBHOOK_STAND_IN_PREFIX = "webhook:"


class MattermostAdapter(PlatformAdapter):
    display_name: ClassVar[str] = "Mattermost"
    channel_on_delete = "archived"
    docs_slug: ClassVar[str | None] = "mattermost"
    # A quiet Mattermost bridge opens no websocket and mints no bot token: it
    # knows each agent's bot by id, for mentions, and calls the API as the
    # admin. Mattermost sends every event to every open socket, so a socket
    # in each process would hand each process every post.
    keeps_quiet_unless_listening: ClassVar[bool] = True
    # Posts reach the bridge over its agents' bots' sockets.
    listens_through_agent_identities: ClassVar[bool] = True

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        """Sign in as the admin user and find the team, as `start` will.

        Through the guarded client, so the admin password is sent only to an
        address the outbound policy allows, checked as the connection is made.
        """
        config = MattermostConnectionConfig.model_validate(connection_config)
        async with guarded_async_client(
            outbound_policy,
            verify=config.verify_tls,
            base_url=_api_base_url(config.url),
            timeout=_MM_REQUEST_TIMEOUT_SECONDS,
        ) as http:
            try:
                login = await http.post(
                    "/users/login",
                    json={
                        "login_id": config.admin_user,
                        "password": config.admin_password,
                    },
                )
            except OutboundURLRefused as exc:
                raise BridgeCredentialError(
                    f"Switch may not connect to Mattermost at {config.url}: {exc}"
                ) from exc
            except httpx.HTTPError as exc:
                raise BridgeCredentialError(
                    f"Could not sign in to Mattermost at {config.url} to check the "
                    f"credentials: {exc}"
                ) from exc
            token = login.headers.get("Token")
            if not login.is_success or not token:
                raise BridgeCredentialError(
                    f"Mattermost refused the sign-in for {config.admin_user}: "
                    f"{_mattermost_error(login)}. Check admin_user and admin_password."
                )
            auth = {"Authorization": f"Bearer {token}"}
            try:
                team = await http.get(
                    f"/teams/name/{quote(config.team_name, safe='')}", headers=auth
                )
                if team.status_code in (403, 404):
                    raise BridgeCredentialError(
                        f"{config.admin_user} signed in, but Mattermost has no team "
                        f"named {config.team_name!r} it can see: "
                        f"{_mattermost_error(team)}"
                    )
                if team.status_code != 200:
                    raise BridgeCredentialError(
                        f"Could not look up the Mattermost team "
                        f"{config.team_name!r}: {_mattermost_error(team)}"
                    )
            except OutboundURLRefused as exc:
                raise BridgeCredentialError(
                    f"Switch may not connect to Mattermost at {config.url}: {exc}"
                ) from exc
            except httpx.HTTPError as exc:
                raise BridgeCredentialError(
                    f"Could not look up the Mattermost team {config.team_name!r}: {exc}"
                ) from exc
            finally:
                try:
                    await http.post("/users/logout", headers=auth)
                except (httpx.HTTPError, OutboundURLRefused):
                    logger.warning(
                        "Could not sign out the Mattermost session opened to check "
                        "%s's credentials; it lasts until the server expires it",
                        config.admin_user,
                        exc_info=True,
                    )

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        """`mattermostdriver` raises its named exceptions only for the status
        codes it maps; anything else — including a bare connection failure —
        surfaces as the underlying `requests` exception, since that is the
        client it wraps. Its named exceptions are `HTTPError`s, so the 401 and
        403 it maps are checked before the `HTTPError` that covers the rest.
        """
        if isinstance(exc, NoAccessTokenProvided | NotEnoughPermissions):
            return "auth_failed"
        if isinstance(
            exc,
            sync_requests.exceptions.ConnectionError | sync_requests.exceptions.Timeout,
        ):
            return "network"
        # `InvalidJSONError` is a `ValueError`, which the shared classifier
        # reads as a config somebody typed wrong. A Mattermost server answering
        # with a proxy's error page is the platform misbehaving.
        if isinstance(
            exc,
            sync_requests.exceptions.HTTPError
            | sync_requests.exceptions.InvalidJSONError,
        ):
            return "platform_error"
        return None

    @classmethod
    def classify_error(cls, exc: BaseException) -> BridgeErrorKind | None:
        """The driver's named exceptions carry no response, so the class says
        the status; any other status arrives as the `requests` error with the
        response still on it. Its errors are `OSError`s, so they are read here
        rather than left to the shared rules."""
        if isinstance(exc, NoAccessTokenProvided):
            return "auth"
        if isinstance(exc, NotEnoughPermissions):
            return "forbidden"
        if isinstance(exc, ResourceNotFound):
            return "not_found"
        if isinstance(exc, FeatureDisabled):
            return "platform_error"
        if isinstance(
            exc,
            sync_requests.exceptions.ConnectionError | sync_requests.exceptions.Timeout,
        ):
            return "network"
        if isinstance(exc, sync_requests.exceptions.HTTPError):
            response = exc.response
            return (
                None
                if response is None
                else error_kind_for_status(response.status_code)
            )
        return None

    @classmethod
    def classify_refusal(cls, exc: BaseException) -> RefusalKind:
        """Read the driver's error out of the chain: `RichContentFailed`
        carries it as its cause.

        "permanent" for a 405 or 413, "bounded" for any other 4xx but 401, 408
        and 429, "transient" for everything else. `mattermostdriver` raises its
        named exceptions without the response, so for those the status is read
        from the class; a status it does not name arrives as the `requests`
        error with the response still on it.

        A transient failure anywhere in the chain wins: a refused thread root
        whose post could not be looked up for the network is worth sending
        again once the lookup can get through.
        """
        if isinstance(exc, RichContentThrottled):
            return "transient"
        kind: RefusalKind = "transient"
        seen: BaseException | None = exc
        while seen is not None:
            if isinstance(
                seen,
                sync_requests.exceptions.ConnectionError
                | sync_requests.exceptions.Timeout,
            ):
                return "transient"
            if isinstance(seen, _REFUSED_FOR_GOOD):
                kind = "permanent"
            elif isinstance(seen, _REFUSED_FOR_NOW):
                if kind != "permanent":
                    kind = "bounded"
            elif isinstance(seen, sync_requests.exceptions.HTTPError):
                status = getattr(seen.response, "status_code", None)
                if isinstance(status, int):
                    if status in _STATUS_REFUSED_FOR_GOOD:
                        kind = "permanent"
                    elif 400 <= status < 500 and status not in _STATUS_TRANSIENT:
                        if kind != "permanent":
                            kind = "bounded"
                    else:
                        return "transient"
            seen = seen.__cause__
        return kind

    draws_session_activity: ClassVar[bool] = True

    #: A problem somebody has to act on still gets its own reply, so it
    #: notifies rather than arriving as a silent edit to a status the reader
    #: has already scrolled past. One per turn, cleared when it clears.
    separate_attention_slot: ClassVar[bool] = True

    #: A Mattermost thread notifies only the people named in it, so the agent's
    #: owner leads — they are who can open Console and act — and an attention
    #: post with nobody to name says as much. This is the legacy ping's policy,
    #: carried over: it is the one that reaches the person who can do something.
    notifies_only_by_mention: ClassVar[bool] = True
    channel_mention: ClassVar[str | None] = "@channel"
    #: `POST /posts/ephemeral`, made as the admin the bridge connects as: the
    #: endpoint needs `create_post_ephemeral`, which a system admin holds.
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "ephemeral"

    #: The status is the turn's one post, not a line beside it, so the clock
    #: advancing is not on its own worth rewriting what a reader is reading.
    #: Elapsed time goes out with the next real change and with the ending.
    redraws_for_elapsed_time: ClassVar[bool] = False

    supports_activity_reactions: ClassVar[bool] = True
    supports_queue_reaction: ClassVar[bool] = True

    #: Each agent posts and reacts as its own bot here, so two agents working
    #: on one message leave two independent 👀 and each is claimed and removed
    #: on its own.
    activity_reactions_per_agent: ClassVar[bool] = True

    #: `find_request_card` reads the channel's recent posts back, so a card
    #: whose send was never acknowledged can be bound to what is actually
    #: there instead of being disclosed as lost.
    recovers_uncertain_posts: ClassVar[bool] = True

    #: Every publication carries its token in a post prop, which is exact and
    #: invisible, so a status is as findable as a card despite printing no
    #: handle of its own.
    carries_publication_marker: ClassVar[bool] = True

    #: An answered card is edited down to its outcome rather than taken back.
    #: The bridge could delete it — it connects as a system admin, so it may
    #: remove any post in the team — but Mattermost is alone in leaving a
    #: "(message deleted)" placeholder behind one removed while a client has
    #: the channel open. A settled card reads better than that tombstone and
    #: keeps the channel a record of what was asked and what was decided.
    removes_answered_cards: ClassVar[bool] = False

    @classmethod
    def claimed_workspace(cls, connection_config: dict[str, object]) -> str | None:
        """The team on its server, compared in canonical form so a trailing
        slash, letter case, a missing scheme or an explicit default port does
        not make the same team look like a different one. Defaults are the
        driver's, so `http://mm` and `mm:8065` are one server and `mm:80`
        another."""
        url = _server_url(str(connection_config["url"]))
        scheme = url.scheme.lower()
        port = url.port
        default_port = _DRIVER_DEFAULT_PORTS.get(scheme)
        host = (url.hostname or "").lower()
        if port is not None and port != default_port:
            host = f"{host}:{port}"
        path = url.path.rstrip("/")
        team = str(connection_config["team_name"]).lower()
        return f"Mattermost team {team} on {scheme}://{host}{path}"

    @classmethod
    def outbound_urls(cls, connection_config: dict[str, object]) -> list[str]:
        # The driver connects without our pinning, so this check at
        # registration, edit and start is the guard for the server URL.
        return [_server_url(str(connection_config["url"])).geturl()]

    def __init__(self, *, config: MattermostConnectionConfig) -> None:
        super().__init__()
        self._config = config
        self._tenant_id: str | None = None
        self._bridge_id: str | None = None

        self._admin_driver: Driver | None = None
        self._team_id: str = ""
        # Set once the admin driver has logged in and the team is known: what
        # a directory search needs. The lifecycle starts the adapter in the
        # background, so a search can arrive before then.
        self._connected = asyncio.Event()
        self._admin_user_id: str = ""

        self._agent_bots: dict[str, dict[str, str]] = {}
        self._bot_drivers: dict[str, Driver] = {}
        # Agents a send found to have no bot, by when to look again
        # (`time.monotonic`).
        self._no_bot_until: dict[str, float] = {}
        # Set to close an agent bot's socket for good: when the adapter stops,
        # or the agent's identity is removed. Each socket runs in a thread of
        # its own that reconnects whenever the connection drops, so without
        # this a stopped bridge's sockets stayed open for the life of the
        # process, handing it every post. A bridge handed from one process to
        # another stops here and starts there.
        self._ws_stops: dict[str, threading.Event] = {}
        self._identity_locks: dict[str, asyncio.Lock] = {}
        # One bot set up or renamed at a time per username, whoever asks:
        # registration, a rename (which takes the old and the new name), or a
        # channel the agent is added to before this process heard it was
        # registered (`_adopt_agent_identity`).
        self._bot_setup_locks: dict[str, asyncio.Lock] = {}
        self._bot_id_to_username: dict[str, str] = {}
        self._bridge_bot_ids: set[str] = set()

        # Dedicated bot that posts admin/system messages (distinct from the
        # admin *user* and from per-agent bots). It can't join a 1:1 DM, so in
        # DM channels admin_message falls back to the agent's own bot.
        self._admin_bot_driver: Driver | None = None
        self._admin_bot_id: str | None = None

        # The admin bot's token, minted by this process and revoked by stop().
        # An agent bot's token id is kept on its `_agent_bots` entry.
        self._admin_bot_token_id: str | None = None

        self._seen_post_ids: OrderedDict[str, None] = OrderedDict()
        self._seen_post_ids_max = 1000
        self._seen_lock = threading.Lock()
        # The bots whose socket has said hello since the adapter started, and
        # each bot's failed connections in a row, read by `listening`;
        # written from each socket's own thread.
        self._listening_bots: set[str] = set()
        self._failed_connections: dict[str, int] = {}
        self._listening_lock = threading.Lock()

        # (agent_name, post_id) currently carrying the working reaction. A
        # reaction belongs to the bot that added it, so two agents on the same
        # post are two independent marks.
        self._marked: set[tuple[str, str, ActivityMark]] = set()

        # Mattermost user id -> username, because a mention is written with the
        # handle and Switch stores the id. Stable for the life of a user, so a
        # hit here saves a round trip on every redraw that carries a mention.
        self._usernames: OrderedDict[str, str] = OrderedDict()
        self._usernames_max = 1000

        # post id -> the buttons last written onto it. A status post is redrawn
        # on every tool call and its buttons change at most twice in a turn, so
        # a redraw compares against this and leaves the props alone when there
        # is nothing to say — patching them means reading the post back first,
        # which is a round trip this bridge's hottest path cannot afford. A
        # post missing from here is treated as changed, so a restart costs one
        # read per post rather than leaving a dead control on it.
        self._post_actions: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        self._post_actions_max = 1000

        self._main_loop: asyncio.AbstractEventLoop | None = None

        # channel id -> channel name (URL slug), for building channel deeplinks.
        self._channel_name_cache: dict[str, str] = {}

        # The server's `TeamSettings.TeammateNameDisplay`, read once per run:
        # it decides whether a bot's display name is rendered anywhere, and
        # under the default ("username") it never is. None once a read has been
        # attempted and could not answer.
        self._name_display_setting: str | None = None
        self._name_display_read = False
        self._name_display_warned = False

        # The server's `MaxPostSize`, read the first time a message is long
        # enough for it to matter. Mattermost refuses a longer post outright.
        self._max_post_size: int | None = None

        # A reply's id -> the id of the thread it is in. Mattermost threads a
        # post only under a thread's root, and Switch is sometimes handed a
        # reply to thread under. Only lookups that found a root are kept.
        self._thread_roots: OrderedDict[str, str] = OrderedDict()

        # This bridge's place on the shared callback listener, installed by the
        # lifecycle service before start. None when the adapter is running
        # without one behind it, which is how most of the tests build it.
        self._callback: CallbackEndpoint | None = None

    def set_callback_endpoint(self, endpoint: CallbackEndpoint) -> None:
        self._callback = endpoint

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
        self._on_agent_joined = on_agent_joined
        self._on_user_joined = on_user_joined
        # Mattermost mints a per-agent bot, so agent joins are detected directly
        # in _handle_user_added; the app-join hook is unused here.
        self._on_app_joined = on_app_joined
        self._main_loop = asyncio.get_event_loop()

        admin_driver = self._create_driver(
            login_id=self._config.admin_user,
            password=self._config.admin_password,
        )
        await self._main_loop.run_in_executor(None, admin_driver.login)
        self._admin_driver = admin_driver

        me = await self._main_loop.run_in_executor(
            None, self._admin_driver.users.get_user, "me"
        )
        self._admin_user_id = me["id"]

        team = await self._main_loop.run_in_executor(
            None, self._admin_driver.teams.get_team_by_name, self._config.team_name
        )
        self._team_id = team["id"]
        self._connected.set()

        await self._ensure_admin_bot()

        await self._start_callbacks()

        logger.info(
            "Mattermost adapter connected to %s as %s",
            self._config.url,
            self._config.admin_user,
        )

    async def stop(self) -> None:
        self._connected.clear()
        for agent_name in list(self._ws_stops):
            self._close_bot_socket(agent_name)
        await self._revoke_minted_tokens()
        self._admin_driver = None
        self._bot_drivers.clear()
        logger.info("Mattermost adapter stopped")

    async def _revoke_minted_tokens(self) -> None:
        """Revoke every token this process minted. Mattermost tokens never
        expire, and the next bridge holder mints its own."""
        token_ids = [
            bot["token_id"] for bot in self._agent_bots.values() if "token_id" in bot
        ]
        if self._admin_bot_token_id is not None:
            token_ids.append(self._admin_bot_token_id)
        for bot in self._agent_bots.values():
            bot.pop("token_id", None)
        self._admin_bot_token_id = None
        await asyncio.gather(*(self._revoke_token(t) for t in token_ids))

    def set_tenant_id(self, tenant_id: str) -> None:
        self._tenant_id = tenant_id

    def set_bridge_id(self, bridge_id: str) -> None:
        self._bridge_id = bridge_id

    def _token_scope(self) -> str:
        parts: list[str] = []
        if self._tenant_id:
            parts.append(f"tenant={self._tenant_id}")
        if self._bridge_id:
            parts.append(f"bridge={self._bridge_id}")
        return " ".join(parts) if parts else f"team={self._config.team_name}"

    def _admin_bot_token_description(self) -> str:
        return f"Switch admin bot token ({self._token_scope()})"

    def _agent_bot_token_description(self) -> str:
        return f"Switch bridge token ({self._token_scope()})"

    async def _revoke_token(self, token_id: str) -> None:
        try:
            # Another replica taking over the bridge revokes our token before
            # we stop, so Mattermost answering 404 is expected.
            with refusals_expected(404):
                await self._mm_api(
                    "post", "/users/tokens/revoke", {"token_id": token_id}
                )
        except Exception as exc:
            if (
                self.classify_error(exc) == "not_found"
                or "already revoked" in str(exc).lower()
            ):
                logger.debug("Mattermost token %s was already revoked", token_id)
                return
            logger.exception(
                "Failed to revoke Mattermost token %s; it stays valid until an "
                "admin revokes it",
                token_id,
            )

    async def _revoke_other_switch_tokens(
        self, bot_id: str, description: str, keep: str
    ) -> None:
        """Revoke the Switch tokens on `bot_id` with `description` other than `keep`.

        Earlier runs of this same bridge leave theirs behind: a crash skips
        stop(), and a process taking the bridge over never knew the previous
        holder's ids. Matching the exact scoped description leaves tokens
        minted by other Switch workspaces or deployments on the same
        Mattermost server untouched."""
        stale: list[str] = []
        try:
            page = 0
            while True:
                result = await self._mm_api(
                    "get",
                    f"/users/{bot_id}/tokens?page={page}&per_page={_TOKEN_PAGE_SIZE}",
                )
                tokens: list[dict[str, Any]] = result  # type: ignore[assignment]
                stale.extend(
                    str(token["id"])
                    for token in tokens
                    if token["id"] != keep
                    and str(token.get("description", "")) == description
                )
                if len(tokens) < _TOKEN_PAGE_SIZE:
                    break
                page += 1
        except Exception:
            logger.exception(
                "Could not list the tokens of Mattermost bot %s; earlier Switch "
                "tokens on it stay valid",
                bot_id,
            )
            return
        await asyncio.gather(*(self._revoke_token(t) for t in stale))

    def _close_bot_socket(self, agent_name: str) -> None:
        """Close an agent bot's socket and keep its thread from reconnecting.
        The thread finishes once the driver notices, within its read timeout,
        and hands nothing over meanwhile."""
        stopped = self._ws_stops.pop(agent_name, None)
        if stopped is not None:
            stopped.set()
        driver = (
            self._admin_bot_driver
            if agent_name == _SWITCH_BOT_SOCKET
            else self._bot_drivers.get(agent_name)
        )
        if driver is not None and getattr(driver, "websocket", None) is not None:
            driver.disconnect()

    # ── Callbacks ────────────────────────────────────────────────────────────

    @property
    def callback_url(self) -> str | None:
        """Where this bridge's presses should be delivered, or None if nowhere.

        None when either half is missing: an operator who has not said how the
        Mattermost server reaches Switch, or an adapter running without a
        listener behind it. A caller building a button asks this first — there
        is no button to draw without an address on it.
        """
        base = self._config.callback_base_url
        if not base or self._callback is None:
            return None
        return f"{base.rstrip('/')}{self._callback.path}"

    async def _start_callbacks(self) -> None:
        """Take presses for this bridge, or say once why there will be none.

        A request card is answerable by typing whether or not it carries a
        button, so no callback address is a reduced service rather than a
        failure to start. It is said out loud because it is otherwise
        invisible: cards keep arriving and simply never have anything to press.
        """
        if self._callback is None:
            return
        url = self.callback_url
        if url is None:
            logger.warning(
                "Mattermost cards on %s will carry no buttons: this bridge has "
                "no callback_base_url, so there is no address to give the "
                "Mattermost server for a press. Requests stay answerable by "
                "typing.",
                self._config.url,
            )
            return
        await self._callback.serve(self._handle_callback)
        logger.info(
            "Mattermost presses for %s will be taken at %s", self._config.url, url
        )

    async def _handle_callback(self, body: dict[str, Any]) -> dict[str, Any]:
        """Someone pressed a button on a card this bridge posted.

        Who pressed comes from the body, which the Mattermost server fills in
        and the button cannot. What the button carried is the card and the
        option, signed with this bridge's key so that a body assembled by
        anything but Mattermost — the route is reachable by whoever can reach
        the port — does not read as a press at all.

        Which card comes from the signed token rather than from the post the
        press arrived on, and is resolved against the stored record. That is
        what makes a press work after a restart: nothing about the card is held
        in memory between posting it and answering it.

        Nothing here dedupes. The same press twice is the same option, by the
        same person, against the same revision, which the shared layer derives
        one command id from — so the second is the first rather than a second
        answer.

        The reply is the one chance to say something to the presser alone:
        Mattermost shows `ephemeral_text` to them and nobody else. A refusal
        raised while the answer is being judged reaches `tell_actor`, which
        leaves it here rather than posting it where the channel would read it.

        Three kinds of button arrive here. An answer to a request card and a
        press on a turn's stop control both go inwards as interactions and are
        judged by the shared layer; a request to see a turn's tool calls is a
        read, answered in the reply itself and going no further than the person
        who asked.

        The stop control's action id is rebuilt on the way in rather than read
        off the wire. Mattermost allows letters and digits in an id, and the id
        the shared layer routes on is neither — so what identifies the press is
        the shape of the context it carried, which is signed.
        """
        if self._callback is None:
            raise CallbackRefused("This bridge takes no callbacks.", status=404)
        press = read_press(self._callback.verification_keys, body)
        if press is None:
            raise CallbackRefused("Not a press this bridge will act on.", status=401)
        if isinstance(press, ActivityPress):
            return await self._show_activity(press)
        if self._on_interaction is None:
            logger.warning(
                "A press on a Switch card in Mattermost channel %s has nowhere "
                "to go: this bridge handles no interactions, so the card should "
                "not have been drawn with buttons.",
                press.channel_id,
            )
            raise CallbackRefused("This bridge handles no presses.", status=404)

        name = await self._username_for(press.user_id)
        if name is None:
            # Refused rather than attributed to the raw id: the id is what the
            # answer is judged against, but the name is what a human actor is
            # created under, and inventing one from an id makes a person who
            # cannot be looked up into a permanent participant named after a
            # lookup failure.
            logger.error(
                "A press in Mattermost channel %s is from a user this bridge "
                "cannot resolve to a handle, so it is not acted on.",
                press.channel_id,
            )
            raise CallbackRefused("Switch could not identify you.", status=500)

        if isinstance(press, InterruptPress):
            action_id, value = INTERRUPT_ACTION, press.turn_id
        elif isinstance(press, CardPress):
            action_id, value = press.action_id, press.value
        else:
            action_id, value = position_action(press.position), press.token

        notices: list[str] = []
        held = _PRESS_NOTICE.set(notices)
        try:
            await self._on_interaction(
                InboundInteraction(
                    channel_id=press.channel_id,
                    sender_id=press.user_id,
                    sender_name=name,
                    sender_display_name=name,
                    action_id=action_id,
                    value=value,
                    message_ref=press.post_id,
                )
            )
        finally:
            _PRESS_NOTICE.reset(held)

        if notices:
            return _ephemeral(notices[0])
        return {}

    async def _show_activity(self, press: ActivityPress) -> dict[str, Any]:
        """Put a turn's tool calls in front of the one person who asked.

        The reply is the whole of the answer. Mattermost shows `ephemeral_text`
        to the presser and nobody else, the channel's history gains nothing,
        and a second reader pressing the same button gets a read of their own.
        It is also why there is no Refresh here: the log is drawn when the
        press arrives, so pressing again is the refresh, and nothing on the
        screen can be older than the press that put it there.

        Two separate questions, both asked. Whether this bridge published that
        turn into that channel is `_resolve_activity`'s, answered against the
        record. Whether this reader may see the channel is Mattermost's, asked
        on every press — a press establishes that the server accepted it, which
        is not a statement about what the presser may read now.

        Every way it can fail says something, and says which thing. A button
        that answers with nothing reads as the press having been dropped, and
        the reader would go on pressing it; a button that answers "gone" when
        this end simply cannot reach the log retires a turn that is still
        running, which the reader cannot come back from.
        """
        resolve = self._resolve_activity
        if resolve is None:
            logger.warning(
                "A Mattermost activity view was pressed on post %s, but this "
                "bridge has nothing to read the log with, so it is refused.",
                press.post_id,
            )
            return _ephemeral(ACTIVITY_FAILED)
        refusal = await self._reads_channel(press.channel_id, press.user_id)
        if refusal is not None:
            return _ephemeral(refusal)
        try:
            snapshot = await resolve(press.channel_id, press.post_id)
        except Exception:
            logger.exception(
                "Reading the activity behind post %s in Mattermost channel %s "
                "failed, so the reader is told rather than left waiting.",
                press.post_id,
                press.channel_id,
            )
            return _ephemeral(ACTIVITY_FAILED)
        if snapshot is None:
            return _ephemeral(ACTIVITY_GONE)
        return _ephemeral(self._activity_text(snapshot))

    async def _reads_channel(self, channel_id: str, user_id: str) -> str | None:
        """Why this person may not see the channel's activity, or None if they may.

        Membership, because that is the audience Mattermost actually holds, and
        it holds it the same way for an open channel, a private one and a
        direct message. It is narrower than readability on an open channel,
        where any member of the team may read without having joined; a reader
        in that position is refused and told so, which is the side to be wrong
        on for a disclosure this message does not already make. That is also
        why the refusal says they are not in the channel rather than that they
        cannot read it — membership is the fact this establishes, and
        readability is not.

        A lookup that cannot answer refuses too. "Mattermost did not say" is
        not "yes", and an audience that cannot be established is one nothing
        should be disclosed to. It is a different sentence, though: a reader
        told they cannot read something goes and asks to be let in, and this
        one has nothing to ask for.
        """
        driver = self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            logger.warning(
                "Cannot establish who is in Mattermost channel %s: the bridge "
                "is not connected, so no activity is shown.",
                channel_id,
            )
            return ACTIVITY_AUDIENCE_UNKNOWN
        try:
            member = await loop.run_in_executor(
                None, driver.channels.get_channel_member, channel_id, user_id
            )
        except ResourceNotFound:
            # An answer rather than a failure: Mattermost says "not a member"
            # with a 404.
            return ACTIVITY_NOT_A_MEMBER
        except NotEnoughPermissions as error:
            # A channel this bridge may not inspect is one whose audience it
            # cannot vouch for — which says nothing about the reader.
            logger.warning(
                "Mattermost will not let this bridge see who is in channel %s "
                "(%s), so no activity is shown.",
                channel_id,
                error,
            )
            return ACTIVITY_AUDIENCE_UNKNOWN
        except Exception as error:
            logger.warning(
                "Mattermost would not say whether user %s is in channel %s "
                "(%s), so no activity is shown.",
                user_id,
                channel_id,
                error,
            )
            return ACTIVITY_AUDIENCE_UNKNOWN
        if bool(member) and member.get("user_id") == user_id:
            return None
        return ACTIVITY_NOT_A_MEMBER

    def _activity_text(self, snapshot: ActivitySnapshot) -> str:
        """The tool calls, and the time the read behind them was taken.

        Stamped because an ephemeral reply stays on the screen until the reader
        dismisses it or reloads, and one left open for twenty minutes is not
        wrong but is not current either. An absolute time rather than a
        relative one: Mattermost renders no clock of its own in a message, so a
        "moments ago" written here would still say that an hour later.
        """
        stamp = f"_Read at {snapshot.read_at.astimezone(UTC):%H:%M:%S} UTC_"
        body = activity_log(
            snapshot.items,
            snapshot.turn,
            escape=self._rich_escape,
            limit=max(1, self.rich_fallback_limit() - len(stamp) - 1),
            markup=self.rich_markup(),
            elapsed_seconds=snapshot.elapsed_seconds,
            heading=True,
        )
        return f"{body}\n{stamp}"

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """Tell one person their answer did not land, where they can see it.

        A press is answered in the reply to the press itself, which Mattermost
        shows to that person alone: the channel is told nothing, and it reaches
        them without the bot needing to be able to open a DM.

        A typed answer has no press to reply to, so it falls back to the base:
        said in the card's own thread, where everyone reading it sees a notice
        addressed to someone else. That is the platform's limit rather than a
        choice — nothing but a callback gives a bot a private reply here.
        """
        notices = _PRESS_NOTICE.get()
        if notices is not None:
            notices.append(text)
            return
        await super().tell_actor(channel_id, actor_ref, actor_name, thread_ref, text)

    async def notify_privately(
        self,
        *,
        channel_id: str,
        channel_name: str | None,
        user_id: str,
        content: str,
        thread_root_id: str | None,
    ) -> None:
        """An ephemeral post: shown in the channel, in the message's thread,
        to the person who posted it and to nobody else, and gone on reload."""
        driver = self._admin_driver
        if self._main_loop is None or driver is None:
            raise RuntimeError("Mattermost is not connected")
        message = self.translate_outbound(content)

        def send(root_id: str | None) -> Any:
            post: dict[str, Any] = {"channel_id": channel_id, "message": message}
            if root_id is not None:
                post["root_id"] = root_id
            return driver.posts.create_ephemeral_post(
                {"user_id": user_id, "post": post}
            )

        await self._in_thread(driver, thread_root_id, send)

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
        bot_driver = await self._sender_driver(sender_name)
        if not bot_driver:
            logger.error("No Mattermost driver found for sender '%s'", sender_name)
            if not self._admin_driver:
                return None
            bot_driver = self._admin_driver
        return await self._create_posts(
            bot_driver,
            channel_id,
            await self._attributed(sender_name, content),
            thread_root_id,
        )

    async def _attributed(self, sender_name: str, text: str) -> str:
        """`text` led by the agent's label, when the sender is an agent.

        The bot's display name carries the label too, but a server left at
        Mattermost's default `TeammateNameDisplay` shows bots by username and
        never shows it, so the body says who is speaking as well. A person
        relayed from another platform is not labelled."""
        agent = await self.agent_rendering(sender_name)
        if not agent.is_agent:
            return text
        if not text:
            return f"**{agent.body_label}**"
        separator = "\n" if "\n" in text else " "
        return f"**{agent.body_label}:**{separator}{text}"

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
        """The card as message attachments under `fallback_text`, which stays
        the post's message: it is what a Mattermost notification shows. A card
        the post cannot carry, or that Mattermost refuses, raises
        `CardRejectedError` before anything is posted, so core sends the text."""
        attachments = self._card_attachments(channel_id, spec)
        attachments[0]["fallback"] = self._card_text(to_text(spec, with_buttons=True))
        props: dict[str, Any] = {_ATTACHMENTS_PROP: attachments}
        size = len(json.dumps(props, ensure_ascii=False))
        if size > _MAX_PROPS:
            raise CardRejectedError(
                f"The card is {size} characters of post props, over Mattermost's "
                f"{_MAX_PROPS}."
            )
        driver = await self._sender_driver(sender_name) or self._admin_driver
        if driver is None:
            raise RuntimeError("Mattermost is not connected.")
        try:
            return await self._post_or_raise(
                driver,
                channel_id,
                await self._attributed(sender_name, fallback_text),
                thread_root_id,
                props,
            )
        except _MATTERMOST_REFUSALS as error:
            raise CardRejectedError(str(error)) from error

    def _card_text(self, text: str) -> str:
        return self.translate_outbound(_defuse_at(text))

    def _card_cell(self, text: str) -> str:
        return self._card_text(text.replace("\n", " ")).replace("|", "\\|")

    def _card_attachments(self, channel_id: str, spec: UISpec) -> list[dict[str, Any]]:
        """The attachments a card draws as. Buttons are drawn only where a
        press can reach this bridge; elsewhere they are listed as text."""
        address = self._button_address()
        text, cell = self._card_text, self._card_cell
        attachments: list[dict[str, Any]] = []
        buttons_drawn = 0
        stage = _CLOSED

        def at(part: int) -> dict[str, Any]:
            nonlocal stage
            if stage > part:
                attachments.append({})
            stage = part
            return attachments[-1]

        def add_text(line: str) -> None:
            attachment = at(_TEXT)
            attachment["text"] = (
                f"{attachment['text']}\n\n{line}" if "text" in attachment else line
            )

        def walk(key: str) -> None:
            nonlocal stage, buttons_drawn
            element = spec.elements[key]
            p = element.props
            children = [spec.elements[c].props for c in element.children]
            if isinstance(p, CardProps):
                if p.title:
                    at(_TITLE)["title"] = text(p.title)
                if p.subtitle:
                    add_text(f"_{text(p.subtitle)}_")
                if p.imageUrl:
                    at(_IMAGE)["image_url"] = p.imageUrl
            elif isinstance(p, TextProps):
                content = text(p.content)
                if p.style == "bold":
                    content = f"**{content}**"
                elif p.style == "muted":
                    content = f"_{content}_"
                add_text(content)
            elif isinstance(p, FieldsProps):
                at(_FIELDS).setdefault("fields", []).extend(
                    {"title": text(f.label), "value": text(f.value), "short": True}
                    for f in children
                    if isinstance(f, FieldProps)
                )
            elif isinstance(p, TableProps):
                table = _md_table(
                    [[cell(c) for c in row] for row in [p.headers, *p.rows]], p.align
                )
                add_text(table + (f"\n{text(p.caption)}" if p.caption else ""))
            elif isinstance(p, ChartProps):
                chart = p.chart
                if isinstance(chart, PieChart):
                    rows = [["", "Value"]] + [
                        [cell(s.label), f"{s.value:g}"] for s in chart.segments
                    ]
                else:
                    rows = [
                        [
                            cell(chart.xLabel or ""),
                            *(cell(s.name) for s in chart.series),
                        ]
                    ]
                    rows += [
                        [cell(c), *(f"{s.values[i]:g}" for s in chart.series)]
                        for i, c in enumerate(chart.categories)
                    ]
                axis = (
                    f" ({text(chart.yLabel)})"
                    if not isinstance(chart, PieChart) and chart.yLabel
                    else ""
                )
                add_text(f"**{text(p.title)}**{axis}\n{_md_table(rows, None)}")
            elif isinstance(p, DividerProps):
                stage = _CLOSED
            elif isinstance(p, ImageProps):
                add_text(f"![{cell(p.alt).replace(']', '')}]({_md_url(p.url)})")
            elif isinstance(p, ActionsProps):
                links = [
                    f"[{cell(b.label).replace(']', '')}]({_md_url(b.url)})"
                    for b in children
                    if isinstance(b, LinkButtonProps)
                ]
                if links:
                    add_text(" · ".join(links))
                buttons = [b for b in children if isinstance(b, ButtonProps)]
                if buttons and address is None:
                    add_text(" · ".join(f"**{cell(b.label)}**" for b in buttons))
                elif buttons and address is not None:
                    url, key = address
                    # A row of its own, as the card groups its buttons.
                    if stage == _ACTIONS:
                        stage = _CLOSED
                    actions = at(_ACTIONS).setdefault("actions", [])
                    for b in buttons:
                        actions.append(
                            card_action(
                                key,
                                url,
                                channel_id,
                                f"switchui{buttons_drawn}",
                                b.label,
                                b.style,
                                *button_action(b),
                            )
                        )
                        buttons_drawn += 1
            for child in element.children:
                walk(child)

        walk(spec.root)
        return attachments or [{}]

    async def settle_card_press(
        self,
        interaction: InboundInteraction,
        label: str,
        *,
        author: str,
        spec: UISpec,
        body: str,
    ) -> None:
        """Take every button off the card and say under it who chose what: a
        card takes one answer, and its links are text, not buttons."""
        driver, loop = self._admin_driver, self._main_loop
        ref = interaction.message_ref
        if driver is None or loop is None or ref is None:
            logger.warning(
                "Cannot mark the card press in Mattermost channel %s as done: "
                "not connected or no post, so its buttons stay pressable",
                interaction.channel_id,
            )
            return
        chosen = _defuse_at(f"✅ {interaction.sender_display_name} chose {label}")
        try:
            post = await loop.run_in_executor(None, driver.posts.get_post, ref)
            props = dict(post.get("props") or {})
            attachments = [
                {k: v for k, v in attachment.items() if k != "actions"}
                for attachment in props.get(_ATTACHMENTS_PROP) or []
            ]
            attachments = [a for a in attachments if a] or [{}]
            attachments[-1]["footer"] = chosen
            props[_ATTACHMENTS_PROP] = attachments
            await loop.run_in_executor(
                None, driver.posts.patch_post, ref, {"props": props}
            )
        except Exception:
            # The press was delivered; only its mark on the card is missing.
            logger.exception(
                "Could not mark the card press on Mattermost post %s as done, so "
                "its buttons stay pressable",
                ref,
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
        """Post an admin/system message natively on Mattermost.

        In a normal channel it goes out as the dedicated Switch Admin bot. A
        1:1 DM channel cannot admit a third bot, so there it falls back to the
        agent bot that owns the DM, lightly marked so it reads as a system
        notice rather than the agent's own voice.

        Renders its own body: every caller passes Switch Markdown, so the
        conversion belongs here rather than at each of them — one of them
        forgetting is how a notice reached a channel with its markup showing.
        """
        poster = await self._admin_poster(
            channel_id, self._admin_body(self.translate_outbound(content), drawn)
        )
        if poster is None:
            return None
        driver, body = poster
        return await self._create_posts(driver, channel_id, body, thread_root_id)

    async def _admin_poster(
        self, channel_id: str, rendered: str
    ) -> tuple[Driver, str] | None:
        """Who posts an admin notice in `channel_id`, and the body the
        `rendered` notice is posted as (`admin_message`). None, logged, when
        nobody here can post it."""
        loop = self._main_loop
        if loop is None:
            logger.error("Cannot post admin message: event loop not initialized")
            return None

        channel_type = await self.get_channel_type(channel_id)
        if channel_type == "direct":
            agent_names = await self.get_channel_agent_names(channel_id)
            driver = self._bot_drivers.get(agent_names[0]) if agent_names else None
            if driver is None:
                driver = self._admin_driver
            if driver is None:
                logger.error("No driver to post admin message in DM %s", channel_id)
                return None
            return driver, _direct_notice(rendered)

        driver = self._admin_bot_driver
        if driver is None:
            logger.warning(
                "Switch Admin bot not provisioned; posting admin message as "
                "admin user in %s",
                channel_id,
            )
            driver = self._admin_driver
        else:
            await self._ensure_admin_bot_in_channel(channel_id)
        if driver is None:
            return None
        return driver, rendered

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
        """The notice as `admin_message` posts it, with the card's buttons
        under it (`_admin_card_attachments`). The post's id is returned, which
        is what a press on one of its buttons carries as `message_ref`.

        Where no press can reach this bridge, where the notice takes more than
        one post, or where Mattermost refuses the buttons, it goes as
        `fallback`, which says what to type instead. A post whose outcome is
        unknown is not followed by the text: it may have landed."""
        if self._button_address() is None:
            logger.warning(
                "A notice in Mattermost channel %s is posted as its typed text, "
                "without its buttons: this bridge has no callback address for "
                "a press to reach",
                channel_id,
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        poster = await self._admin_poster(channel_id, self.translate_outbound(content))
        if poster is None:
            return None
        driver, body = poster
        limit = await self._post_limit(body)
        if len(body) > limit:
            logger.warning(
                "A notice for Mattermost channel %s is %d characters, over the %d "
                "one post takes; posting its typed text without its buttons",
                channel_id,
                len(body),
                limit,
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        attachments = self._admin_card_attachments(channel_id, spec, expires_at)
        try:
            return await self._post_or_raise(
                driver,
                channel_id,
                body,
                thread_root_id,
                {_ATTACHMENTS_PROP: attachments} if attachments else None,
            )
        except _MATTERMOST_REFUSALS as error:
            logger.warning(
                "Mattermost refused the buttons on a notice in %s (%s); posting "
                "its typed text",
                channel_id,
                error,
            )
            return await self.admin_message(channel_id, fallback, thread_root_id)
        except Exception as error:
            logger.error(
                "Failed to send Mattermost message to %s: %s", channel_id, error
            )
            return None

    def draws_admin_cards(self) -> bool:
        return self._button_address() is not None

    async def update_admin_card(
        self,
        channel_id: str,
        message_ref: str,
        content: str,
        spec: UISpec | None,
        expires_at: datetime | None,
    ) -> None:
        """Rewrite the notice as `content`, with the buttons of `spec` signed
        afresh, or none. Drawn from the arguments alone: the process that
        posted the notice may not be this one, and Mattermost hands a post
        back without its actions' integrations. Of the post itself only the
        props the server put there are kept. With no callback address left to
        sign for, the buttons go."""
        driver, loop = self._admin_driver, self._main_loop
        if driver is None or loop is None:
            logger.warning(
                "Cannot update the notice %s in Mattermost channel %s: not "
                "connected, so it stays as it was",
                message_ref,
                channel_id,
            )
            return
        if spec is not None and self._button_address() is None:
            logger.warning(
                "The notice %s in Mattermost channel %s is redrawn without its "
                "buttons: this bridge has no callback address left for a press "
                "to reach",
                message_ref,
                channel_id,
            )
        try:
            body = self.translate_outbound(content)
            if await self.get_channel_type(channel_id) == "direct":
                body = _direct_notice(body)
            limit = await self._post_limit(body)
            if len(body) > limit:
                logger.warning(
                    "Cannot update the notice %s in Mattermost channel %s: its "
                    "new text is %d characters, over the %d one post takes, so "
                    "it stays as it was",
                    message_ref,
                    channel_id,
                    len(body),
                    limit,
                )
                return
            post = await loop.run_in_executor(None, driver.posts.get_post, message_ref)
            props = dict(post.get("props") or {})
            attachments = self._admin_card_attachments(channel_id, spec, expires_at)
            if attachments:
                props[_ATTACHMENTS_PROP] = attachments
            else:
                props.pop(_ATTACHMENTS_PROP, None)
            await loop.run_in_executor(
                None,
                driver.posts.patch_post,
                message_ref,
                {"message": body, "props": props},
            )
        except Exception as error:
            logger.warning(
                "Mattermost refused to update the notice %s in %s (%s), so it "
                "stays as it was",
                message_ref,
                channel_id,
                error,
            )

    def _admin_card_attachments(
        self, channel_id: str, spec: UISpec | None, expires_at: datetime | None
    ) -> list[dict[str, Any]]:
        """What goes under an admin card's text: one attachment holding an
        action for each of the card's buttons, signed as an agent card's are
        (`card_action`) with the button's action id and value, and when the
        card expires as its footer. Only the buttons are drawn; the text is
        the post's message. A press is resolved by action id and value against
        the room's copy of the card, never by where the button sat, since a
        redraw can take buttons away. No buttons where a press cannot reach
        this bridge."""
        attachment: dict[str, Any] = {}
        address = self._button_address()
        if spec is not None and address is not None:
            url, key = address
            attachment["actions"] = [
                card_action(
                    key,
                    url,
                    channel_id,
                    f"switchui{index}",
                    button.label,
                    button.style,
                    *button_action(button),
                )
                for index, button in enumerate(card_buttons(spec))
            ]
        if expires_at is not None:
            attachment["footer"] = f"Expires at {expires_at.astimezone(UTC):%H:%M} UTC"
        return [attachment] if attachment else []

    def direct_prompt_unavailable(self) -> str | None:
        if (
            self._admin_bot_driver is None
            or self._admin_bot_id is None
            or self._main_loop is None
        ):
            return (
                "Switch's bot isn't connected to Mattermost right now, so use "
                "the code instead."
            )
        if self._button_address() is None:
            return (
                "This Mattermost connection has no callback address, so its "
                "buttons couldn't be pressed. Use the code instead."
            )
        return None

    async def send_direct_prompt(
        self, external_user_id: str, prompt: DirectPrompt
    ) -> str:
        """Message one person in the Switch Admin bot's own direct channel with
        them.

        The bot cannot join a DM between two others, but it can always open
        one of its own. Each button is signed the way a card's answer buttons
        are, so `_handle_callback` reads a press as the same `Press` and hands
        it on with the post it sits on as its `message_ref`, which is the id
        returned here.

        Only a process holding the bridge has the bot's driver: a quiet one
        mints no bot token, and says the prompt cannot go out from there.
        """
        driver = self._admin_bot_driver
        bot_id = self._admin_bot_id
        loop = self._main_loop
        if driver is None or bot_id is None or loop is None:
            logger.warning(
                "Cannot send a direct prompt on %s: this process has no driver "
                "for the Switch Admin bot.",
                self._config.url,
            )
            raise DirectMessageUnavailable(
                "Switch's bot isn't connected to Mattermost right now, so use "
                "the code instead."
            )
        address = self._button_address()
        if address is None:
            raise DirectMessageUnavailable(
                "This Mattermost connection has no callback address, so its "
                "buttons couldn't be pressed. Use the code instead."
            )
        url, key = address
        props = {
            _ATTACHMENTS_PROP: [
                {"actions": prompt_actions(key, url, prompt.token, prompt.labels)}
            ]
        }
        try:
            channel = await loop.run_in_executor(
                None,
                driver.channels.create_direct_message_channel,
                [bot_id, external_user_id],
            )
            channel_id = str(channel.get("id") or "")
            if not channel_id:
                raise RuntimeError(
                    "Mattermost opened a direct channel but returned no id."
                )
            return await self._post_or_raise(
                driver, channel_id, self.translate_outbound(prompt.text), None, props
            )
        except _DEFINITE_REFUSALS as e:
            logger.warning(
                "Mattermost refused a direct prompt to user %s: %s",
                external_user_id,
                e,
            )
            raise DirectMessageUnavailable(
                "Mattermost wouldn't let Switch's bot message this account, so "
                "use the code instead."
            ) from e

    def direct_prompt_link(self, message_ref: str) -> str | None:
        """The post's permalink, on `public_url` only: `url` is often an address
        only Switch can reach (the bundled deployment's
        `http://mattermost:8065`), and a link that opens nothing is worse than
        no link."""
        if not self._config.public_url:
            return None
        base = self._config.public_url.rstrip("/")
        return f"{base}/{self._config.team_name}/pl/{message_ref}"

    async def settle_direct_prompt(self, message_ref: str, text: str) -> None:
        """Replace an answered prompt's text and take its buttons off.

        Edited as the bot that sent it where this process has it, and as the
        admin user where it does not: a press reaches whichever process the
        callback address leads to, and only the one holding the bridge has
        the bot's token.
        """
        driver = self._admin_bot_driver or self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            logger.warning(
                "Cannot replace Mattermost prompt %s: not connected. It was "
                "answered: %s",
                message_ref,
                text,
            )
            return
        try:
            props = await self._props_with_actions(driver, loop, message_ref, [])
            await loop.run_in_executor(
                None,
                driver.posts.patch_post,
                message_ref,
                {"message": self.translate_outbound(text), "props": props},
            )
        except Exception as e:
            logger.warning(
                "Could not replace Mattermost prompt %s: %s. It was answered: %s",
                message_ref,
                e,
                text,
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
        """Upload the file with the agent's own bot and attach it to a post —
        full identity and threading parity with text messages."""
        loop = self._main_loop
        if loop is None:
            logger.error("Cannot send attachment: event loop not initialized")
            return None
        driver = await self._sender_driver(sender_name)
        if not driver:
            logger.error("No Mattermost driver found for sender '%s'", sender_name)
            if not self._admin_driver:
                return None
            driver = self._admin_driver

        def _upload() -> list[str]:
            result = driver.files.upload_file(
                channel_id,
                files={"files": (filename, io.BytesIO(data), mimetype)},
            )
            return [info["id"] for info in result.get("file_infos", [])]

        try:
            file_ids = await loop.run_in_executor(None, _upload)
        except Exception as e:
            logger.error(
                "Failed to upload attachment '%s' to Mattermost channel %s: %s",
                filename,
                channel_id,
                e,
            )
            file_ids = []
        if not file_ids:
            return await super().send_attachment(
                channel_id,
                sender_name,
                filename,
                mimetype,
                data,
                caption,
                thread_root_id,
            )

        post: dict[str, Any] = {
            "channel_id": channel_id,
            "message": await self._attributed(
                sender_name, self.translate_outbound(caption) if caption else ""
            ),
            "file_ids": file_ids,
        }
        try:
            result = await self._create_threaded_post(driver, post, thread_root_id)
            post_id: str = result.get("id", "")
            return post_id or None
        except Exception as e:
            logger.error(
                "Failed to post attachment '%s' to Mattermost channel %s: %s",
                filename,
                channel_id,
                e,
            )
            return None

    async def send_attachments(
        self,
        channel_id: str,
        sender_name: str,
        files: list[OutboundAttachment],
        caption: str | None = None,
        thread_root_id: str | None = None,
    ) -> str | None:
        """Upload several files and attach them all to ONE post — Mattermost
        posts natively carry a list of file ids."""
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
        loop = self._main_loop
        if loop is None:
            logger.error("Cannot send attachments: event loop not initialized")
            return None
        driver = await self._sender_driver(sender_name)
        if not driver:
            logger.error("No Mattermost driver found for sender '%s'", sender_name)
            if not self._admin_driver:
                return None
            driver = self._admin_driver

        def _upload_all() -> list[str]:
            ids: list[str] = []
            for file in files:
                result = driver.files.upload_file(
                    channel_id,
                    files={
                        "files": (file.filename, io.BytesIO(file.data), file.mimetype)
                    },
                )
                ids.extend(info["id"] for info in result.get("file_infos", []))
            return ids

        try:
            file_ids = await loop.run_in_executor(None, _upload_all)
        except Exception as e:
            logger.error(
                "Failed to upload %d attachments to Mattermost channel %s: %s",
                len(files),
                channel_id,
                e,
            )
            file_ids = []
        if not file_ids:
            return await super().send_attachments(
                channel_id, sender_name, files, caption, thread_root_id
            )

        post: dict[str, Any] = {
            "channel_id": channel_id,
            "message": await self._attributed(
                sender_name, self.translate_outbound(caption) if caption else ""
            ),
            "file_ids": file_ids,
        }
        try:
            result = await self._create_threaded_post(driver, post, thread_root_id)
            post_id: str = result.get("id", "")
            return post_id or None
        except Exception as e:
            logger.error(
                "Failed to post %d attachments to Mattermost channel %s: %s",
                len(files),
                channel_id,
                e,
            )
            return None

    async def _create_posts(
        self,
        driver: Driver,
        channel_id: str,
        content: str,
        thread_root_id: str | None,
    ) -> str | None:
        """Post `content` as however many posts the server's limit needs.

        The parts go out in order, each in `thread_root_id`'s thread when there
        is one. Returns the FIRST post's id: that is the one the bridge maps
        the room event to, so a reply threads under the start of what was said
        rather than its tail. `None` when not even the first part was taken.

        Raises `MessagePartlySent` when a later part is refused, after saying
        in the channel that the rest is missing.
        """
        parts = split_markdown(content, await self._post_limit(content))
        first_id = await self._create_post(driver, channel_id, parts[0], thread_root_id)
        if first_id is None:
            return None
        await self._post_rest(driver, channel_id, parts, thread_root_id, first_id)
        return first_id

    async def _post_rest(
        self,
        driver: Driver,
        channel_id: str,
        parts: list[str],
        thread_root_id: str | None,
        first_id: str,
    ) -> None:
        """Post every part after the first, which is already `first_id`.

        A refused part ends the run: the channel is told how much of the
        message it has, and `MessagePartlySent` is raised."""
        for index, part in enumerate(parts[1:], start=1):
            if await self._create_post(driver, channel_id, part, thread_root_id):
                continue
            logger.error(
                "Only %d of %d parts of a message reached Mattermost channel %s",
                index,
                len(parts),
                channel_id,
            )
            notice = (
                f"_Only {index} of {len(parts)} parts of this message could be "
                "delivered; Mattermost rejected the rest._"
            )
            if (
                await self._create_post(driver, channel_id, notice, thread_root_id)
                is None
            ):
                logger.error(
                    "Could not tell Mattermost channel %s that the message %s is "
                    "missing its last %d parts; nothing there says it is cut short",
                    channel_id,
                    first_id,
                    len(parts) - index,
                )
            raise MessagePartlySent(
                platform="Mattermost",
                first_ref=first_id,
                delivered=index,
                total=len(parts),
            )

    async def _post_limit(self, content: str) -> int:
        """The longest post this server accepts, asked for only when `content`
        is longer than every server accepts.

        Only an answer is kept. A read that fails splits this message at
        `_MAX_POST` and is tried again for the next one, so a passing fault
        does not hold every later message to the smallest limit."""
        if len(content) <= _MAX_POST:
            return _MAX_POST
        if self._max_post_size is None:
            self._max_post_size = await self._read_max_post_size()
        return _MAX_POST if self._max_post_size is None else self._max_post_size

    async def _read_max_post_size(self) -> int | None:
        """`MaxPostSize` from the client config, which any signed-in user can
        read; `None`, with a warning, when the server does not answer with one."""
        try:
            config = await self._mm_api("get", "/config/client?format=old")
            size = int(config["MaxPostSize"])
        except Exception as e:
            logger.warning(
                "Could not read MaxPostSize from the Mattermost client config "
                "(%s); splitting this message at %d characters and asking again "
                "for the next",
                e,
                _MAX_POST,
            )
            return None
        if size <= 0:
            logger.warning(
                "Mattermost reported a MaxPostSize of %d; splitting this message "
                "at %d characters and asking again for the next",
                size,
                _MAX_POST,
            )
            return None
        return size

    async def _create_post(
        self,
        driver: Driver,
        channel_id: str,
        content: str,
        thread_root_id: str | None,
        props: dict[str, Any] | None = None,
    ) -> str | None:
        try:
            return await self._post_or_raise(
                driver, channel_id, content, thread_root_id, props
            )
        except Exception as e:
            logger.error("Failed to send Mattermost message to %s: %s", channel_id, e)
            return None

    async def _post_or_raise(
        self,
        driver: Driver,
        channel_id: str,
        content: str,
        thread_root_id: str | None,
        props: dict[str, Any] | None,
    ) -> str:
        """Create a post and hand back its id, or raise saying why not.

        `_create_post` is the swallowing wrapper for callers whose failure is
        cosmetic. A publication's is not: the exception carries what Mattermost
        actually said, which is the difference between a caller that can retry
        sensibly and one that only knows it got `None`.
        """
        post: dict[str, Any] = {"channel_id": channel_id, "message": content}
        if props:
            post["props"] = props
        result = await self._create_threaded_post(driver, post, thread_root_id)
        post_id: str = result.get("id", "")
        if not post_id:
            raise RuntimeError("Mattermost accepted the post but returned no id.")
        return post_id

    async def _create_threaded_post(
        self, driver: Driver, post: dict[str, Any], thread_root_id: str | None
    ) -> dict[str, Any]:
        def send(root_id: str | None) -> dict[str, Any]:
            body = dict(post)
            if root_id is not None:
                body["root_id"] = root_id
            result: dict[str, Any] = driver.posts.create_post(body)
            return result

        return await self._in_thread(driver, thread_root_id, send)

    async def _in_thread[T](
        self,
        driver: Driver,
        thread_root_id: str | None,
        send: Callable[[str | None], T],
    ) -> T:
        """Run `send` with the root id to thread under, on the driver's thread.

        Mattermost takes only a thread's root as `root_id` and refuses a reply's
        id with a 400. Switch is handed a reply to thread under whenever what it
        answers was itself posted in a thread, so on any 400 the reference is
        looked up, and if it is a reply `send` is tried once more under the
        root of its thread. The refusal's text is not consulted: Mattermost
        translates it, and the driver keeps nothing else of the response.

        A root found this way is remembered for the reference. A send under a
        remembered root that is refused forgets it and looks the reference up
        again, once, since the thread may have changed since.
        """
        loop = self._main_loop
        if loop is None:
            raise RuntimeError("Mattermost is not connected.")
        if thread_root_id is None:
            return await loop.run_in_executor(None, send, None)
        known_root = self._thread_root_for(thread_root_id)
        if known_root is not None and known_root != thread_root_id:
            try:
                return await loop.run_in_executor(None, send, known_root)
            except (InvalidOrMissingParameters, ResourceNotFound) as error:
                logger.warning(
                    "Mattermost refused %s, the remembered thread root of %s "
                    "(%s); looking %s up again",
                    known_root,
                    thread_root_id,
                    error,
                    thread_root_id,
                )
                self._thread_roots.pop(thread_root_id, None)
                refusal: InvalidOrMissingParameters | ResourceNotFound = error
        else:
            try:
                return await loop.run_in_executor(None, send, thread_root_id)
            except InvalidOrMissingParameters as error:
                refusal = error
        root = await self._root_of_reply(driver, thread_root_id, refusal)
        return await loop.run_in_executor(None, send, root)

    def _thread_root_for(self, thread_root_id: str | None) -> str | None:
        """The root `thread_root_id` is known to resolve to, or itself."""
        if thread_root_id is None:
            return None
        known_root = self._thread_roots.get(thread_root_id)
        if known_root is None:
            return thread_root_id
        self._thread_roots.move_to_end(thread_root_id)
        return known_root

    async def _root_of_reply(
        self,
        driver: Driver,
        post_id: str,
        refusal: InvalidOrMissingParameters | ResourceNotFound,
    ) -> str:
        """The root of the thread `post_id` is a reply in, or `refusal` raised
        when Mattermost cannot say it is a reply in one."""
        loop = self._main_loop
        assert loop is not None
        try:
            referenced = await loop.run_in_executor(
                None, driver.posts.get_post, post_id
            )
        except Exception as lookup_error:
            logger.warning(
                "Mattermost refused a post threaded under %s (%s), and looking "
                "%s up to find its thread failed: %s",
                post_id,
                refusal,
                post_id,
                lookup_error,
            )
            raise refusal from lookup_error
        root = referenced.get("root_id") if isinstance(referenced, dict) else None
        if not isinstance(root, str) or not root or root == post_id:
            logger.warning(
                "Mattermost refused a post threaded under %s (%s), and %s is a "
                "thread root, so threading was not the problem",
                post_id,
                refusal,
                post_id,
            )
            raise refusal
        self._thread_roots[post_id] = root
        if len(self._thread_roots) > _MAX_THREAD_ROOTS:
            self._thread_roots.popitem(last=False)
        return root

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        """Rewrite a post, continuing in its thread when the new text is
        longer than one post.

        The post keeps the first part, and the rest follows it in its thread
        (the post's own, when it is a thread's root) from the bot that wrote
        it, so the edit reads as the post went on. Where that cannot be done,
        the post is written to as much as fits and says it was cut short.
        Each call that runs over posts its own follow-ups.
        """
        if not self._admin_driver or not self._main_loop:
            logger.error("Cannot update message: Mattermost client not connected")
            return
        try:
            await self._update_post(
                self._admin_driver,
                self._main_loop,
                channel_id,
                message_ref,
                await self._attributed_edit(
                    self._admin_driver, self._main_loop, message_ref, new_content
                ),
            )
        except Exception as e:
            logger.error("Failed to update Mattermost post %s: %s", message_ref, e)

    async def _update_post(
        self,
        admin: Driver,
        loop: asyncio.AbstractEventLoop,
        channel_id: str,
        message_ref: str,
        new_content: str,
    ) -> None:
        limit = await self._post_limit(new_content)
        parts = split_markdown(new_content, limit)
        if len(parts) == 1:
            await self._patch_message(admin, loop, message_ref, new_content)
            return

        try:
            post = await loop.run_in_executor(None, admin.posts.get_post, message_ref)
        except Exception as e:
            logger.error(
                "Could not read Mattermost post %s to continue its %d-character "
                "edit in its thread (%s); writing what fits and marking it cut short",
                message_ref,
                len(new_content),
                e,
            )
            await self._patch_truncated(admin, loop, message_ref, new_content, limit)
            return
        driver = self._author_driver(str(post.get("user_id", "")))
        if driver is None:
            logger.error(
                "Mattermost post %s was not written by a bot this bridge drives, "
                "so the rest of its %d-character edit cannot follow it as the "
                "same author; writing what fits and marking it cut short",
                message_ref,
                len(new_content),
            )
            await self._patch_truncated(admin, loop, message_ref, new_content, limit)
            return

        await self._patch_message(admin, loop, message_ref, parts[0])
        thread_root_id = str(post.get("root_id") or "") or message_ref
        try:
            await self._post_rest(
                driver, channel_id, parts, thread_root_id, message_ref
            )
        except MessagePartlySent as e:
            logger.error(
                "The edit of Mattermost post %s was cut short: %s", message_ref, e
            )

    async def _attributed_edit(
        self,
        admin: Driver,
        loop: asyncio.AbstractEventLoop,
        message_ref: str,
        new_content: str,
    ) -> str:
        """`new_content` led by the label of the agent whose post it rewrites,
        so an edit keeps saying who is speaking. The post is read for its
        author; a post that cannot be read is rewritten without the label, and
        a warning says so."""
        try:
            post = await loop.run_in_executor(None, admin.posts.get_post, message_ref)
        except Exception as e:
            logger.warning(
                "Could not read Mattermost post %s to keep its agent's label "
                "through an edit (%s); editing it without the label",
                message_ref,
                e,
            )
            return new_content
        agent_name = self._bot_id_to_username.get(str(post.get("user_id", "")))
        if agent_name is None:
            return new_content
        return await self._attributed(agent_name, new_content)

    def _author_driver(self, user_id: str) -> Driver | None:
        """The driver that posts as `user_id`, when it is one of this bridge's
        own identities."""
        agent_name = self._bot_id_to_username.get(user_id)
        if agent_name is not None:
            return self._bot_drivers.get(agent_name)
        if user_id and user_id == self._admin_bot_id:
            return self._admin_bot_driver
        if user_id and user_id == self._admin_user_id:
            return self._admin_driver
        return None

    async def _patch_truncated(
        self,
        admin: Driver,
        loop: asyncio.AbstractEventLoop,
        message_ref: str,
        content: str,
        limit: int,
    ) -> None:
        """Write as much of `content` as fits, ending in a line that says the
        rest is missing, for an edit whose remainder has nowhere to go."""
        marker = f"\n\n{_EDIT_CUT_SHORT}"
        head = split_markdown(content, limit - len(marker))[0]
        await self._patch_message(admin, loop, message_ref, head + marker)

    @staticmethod
    async def _patch_message(
        admin: Driver, loop: asyncio.AbstractEventLoop, message_ref: str, message: str
    ) -> None:
        await loop.run_in_executor(
            None, admin.posts.patch_post, message_ref, {"message": message}
        )

    # ── SDK session publication ──────────────────────────────────────────────

    def rich_fallback_limit(self) -> int:
        return _MAX_POST

    def rich_fallback_text(self, content: RichContent) -> str:
        """What a publication says, with nothing that needed looking up.

        The renderers are the same ones `post_rich` uses; what is missing is
        the mention and the responder's handle, both of which come from an id
        Switch holds and a call to Mattermost to turn it into a name. This is
        the string that goes in a `RichContentFailed`, where a failed lookup
        on top of a failed post would say nothing useful anyway.

        Drawn without controls because nothing carries them here. A card that
        dropped an option from its body on the promise of a button, and then
        went out as the text of a failure, would ask for a choice it had
        stopped printing.
        """
        return self._draw(content, mention=None, responder=None, controls=False).text

    def _draw(
        self,
        content: RichContent,
        *,
        mention: str | None,
        responder: str | None,
        controls: bool,
    ) -> Drawn:
        escape = self._rich_escape
        limit = self.rich_fallback_limit()
        markup = self.rich_markup()
        if isinstance(content, TurnActivity):
            # Charged to the same budget as the status it follows: a post that
            # just fits, plus a line saying it reached nobody, is a post
            # Mattermost refuses. The note under a queued turn's stop control
            # is charged the same way, and for the same reason.
            lines = []
            if self._offers_interrupt(content) and content.turn.status == "queued":
                lines.append(INTERRUPT_QUEUED_NOTE)
            if content.notify_unreachable:
                lines.append(self.unnotified_notice())
            tail = "".join(f"\n{line}" for line in lines)
            return Drawn(
                text=turn_status(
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
                + tail,
                answerable=False,
            )
        # The handle goes on its own line rather than in front of the heading:
        # a card is a block, and a handle wedged before "**Permission needed**"
        # reads as part of the heading. It is charged to the same budget, or a
        # form that just fits becomes a post Mattermost refuses. So is the
        # notice below it, which is the same admission the turn status makes:
        # a request nobody was named in is a request nobody was asked.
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
            control_label_limit=MAX_BUTTON_LABEL if controls else None,
            tick_menu=False,
        )
        return replace(drawn, text=f"{lead}{drawn.text}{tail}")

    def _button_address(self) -> tuple[str, str] | None:
        """Where a press goes and what signs it, or None if this bridge takes none.

        All three have to hold and they are settled at different moments: an
        address the Mattermost server can reach, a place on the shared listener
        for a press to arrive at, and something to route it to once it has.

        A question about offering a button, and only that. Taking one off asks
        the post instead: a deployment that has withdrawn its callback address
        is exactly the one whose old buttons most need removing, and it is the
        one this answers None for.
        """
        url = self.callback_url
        endpoint = self._callback
        if url is None or endpoint is None or self._on_interaction is None:
            return None
        return url, endpoint.key

    def _offers_interrupt(self, content: RichContent) -> bool:
        """Whether this post gets a control that stops the agent's current work.

        Three things, each removing it on its own: something running to stop,
        named by the caller when the message was drawn; this message's own turn
        still unfinished, so that scrolling back to yesterday's turn does not
        offer a control over today's work; and somewhere for a press to go.

        Asked before the text is drawn as well as when the buttons are built,
        because a queued turn's control needs a line saying what it stops and
        that line is part of the post's body.
        """
        return (
            isinstance(content, TurnActivity)
            and content.interrupt_turn_id is not None
            and content.turn.status not in TURN_ENDED
            and self._button_address() is not None
        )

    def _controls(
        self, channel_id: str, content: RichContent, drawn: Drawn
    ) -> list[dict[str, Any]]:
        """A post's buttons: a card's options, or a turn's way into its log.

        Nothing at all is an ordinary answer: a settled card has no options
        left, a bridge with no callback address has nowhere for a press to go,
        and a card that cannot be answered where it is showing says so — a live
        control under that sentence invites the refusal the sentence just
        explained. Because every redraw builds this again, the buttons come off
        a card at the moment it stops being pressable, without anything having
        to remember that it once had them.

        A turn's status earns the button into its log whatever state it is in,
        the attention slot included. The log is read when the press arrives
        rather than drawn into the post, so a running turn's is as current as
        an ended turn's and neither goes stale on the channel — and a message
        saying somebody has to act is the one a reader most needs to be able
        to ask what happened from.

        The stop control beside it is the one button here that does go stale,
        because what it offers depends on there being work to stop. It comes
        and goes over a turn's life, which is why a redraw has to be able to
        rewrite a status post's buttons at all.

        Whether the drawing earned the option buttons comes from `drawn` rather
        than from reading the request a second time. A body cut short of the
        difference between two options is one a reader cannot decide from, and
        only the renderer that cut it knows that. A press would still resolve
        against the stored record and settle the request, so the whole of the
        protection is not offering the button.
        """
        address = self._button_address()
        if address is None:
            return []
        url, key = address
        if isinstance(content, TurnActivity):
            actions = []
            if self._resolve_activity is not None:
                actions.append(activity_action(key, url, channel_id))
            turn_id = content.interrupt_turn_id
            if turn_id is not None and self._offers_interrupt(content):
                actions.append(interrupt_action(key, url, channel_id, turn_id))
            return actions
        if not isinstance(content, RequestCard) or not drawn.answerable:
            return []
        controls = offered_controls(content.request)
        if not controls:
            return []
        return answer_actions(key, url, content.reference.token, controls)

    async def _render_rich(self, channel_id: str, content: RichContent) -> _Rendered:
        mention = await self._mention(content.notify_external_id)
        responder = (
            await self._mention(content.responder_external_id)
            if isinstance(content, RequestCard)
            else None
        )
        controls = (
            isinstance(content, RequestCard) and self._button_address() is not None
        )
        drawn = self._draw(
            content, mention=mention, responder=responder, controls=controls
        )
        actions = self._controls(channel_id, content, drawn)
        if not controls:
            return _Rendered(text=drawn.text, actions=actions, plain=drawn.text)
        # The body drops an option only where a button carries it, so wherever
        # buttons were possible the card is also drawn as if none were. That
        # second drawing is what a failure is reported with, and it is what
        # goes on the post itself when the card turned out to earn no controls
        # — which is not known until it has been drawn, because a form too big
        # to show faithfully is discovered by drawing it.
        plain = self._draw(
            content, mention=mention, responder=responder, controls=False
        ).text
        return _Rendered(
            text=drawn.text if actions else plain, actions=actions, plain=plain
        )

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        """Post a turn's status or a request's form as the agent's own bot.

        The recovery marker rides along in the post's props rather than in
        anything a reader sees, so a post whose response was lost can be found
        again by `find_request_card` instead of being sent twice.

        Raises on every failure, unlike `send_message`, which reports one by
        returning `None`: a publication that silently did not happen is a
        reservation that never gets retried and a turn the channel never sees.
        What it raises is the point — `RichContentFailed` is the caller's
        licence to discard the reservation, so it is reserved for a refusal
        Mattermost actually gave. A send whose outcome nobody knows raises the
        transport's own error and keeps the reservation.
        """
        rendered = await self._render_rich(channel_id, content)
        driver = await self._sender_driver(agent_name)
        if driver is None:
            raise RichContentFailed(
                f"No Mattermost bot for agent {agent_name!r}, so its activity "
                f"cannot be posted in channel {channel_id}.",
                text=rendered.plain,
            )
        token = (
            content.publication_token
            if isinstance(content, TurnActivity)
            else content.reference.token
        )
        props: dict[str, Any] = {}
        if token:
            props[_PUBLICATION_PROP] = token
        if rendered.actions:
            props[_ATTACHMENTS_PROP] = [{"actions": rendered.actions}]
        try:
            ref = await self._post_or_raise(
                driver,
                channel_id,
                await self._attributed(agent_name, rendered.text),
                thread_root_id,
                props or None,
            )
        except Exception as error:
            failure = _as_rich_failure(
                error,
                description=f"Mattermost refused the post in channel {channel_id}",
                text=rendered.plain,
            )
            if failure is None:
                raise
            raise failure from error
        self._remember_actions(ref, rendered.actions)
        return ref

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        """Redraw a publication in place, and say so when it did not happen.

        Not `update_message`: that one logs and returns, which is right for the
        legacy status line nobody is waiting on and wrong here. A card that
        failed to redraw is still showing a settled request as open, and the
        caller has a reply to post about it — but only if it is told.

        Edited as the agent's own bot where there is one. Mattermost keeps the
        original author through a patch either way, so the fallback to the
        admin driver changes who a reader sees the post from not at all; what
        it changes is the permission the edit is made with, and an agent bot
        editing its own post is the narrower of the two.

        Says "did not happen" only where Mattermost refused the edit. An edit
        whose outcome is unknown may well have landed, and reporting it as a
        refusal buys a fallback reply about a card that is already correct.

        A post's buttons are carried in its props, so the props are part of the
        edit — which is what takes them off a card the moment it stops being
        answerable, and off a status post the moment its turn ends. Part of
        every card's edit, not just the edits of a bridge that could put a
        button on: a deployment that has since dropped its callback address can
        offer no new button and has old ones still inviting a press at a route
        that has gone.

        A status post's props are rewritten only when its buttons have actually
        changed, which over a turn is at most twice. Writing props means reading
        the post back first, and a status post is redrawn on every tool call —
        the round trip belongs on the edit that has something to say, not on the
        hundred that are redrawing the same two buttons under new text.
        """
        # A post notifies; an edit does not. Repeating the mention on every
        # redraw would be a handle in the channel that never resolves to
        # anything new for the person it names.
        rendered = await self._render_rich(
            channel_id, replace(content, notify_external_id=None)
        )
        driver = await self._sender_driver(agent_name) or self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            raise RichContentFailed(
                "Mattermost is not connected, so the post could not be updated.",
                text=rendered.plain,
            )
        try:
            patch: dict[str, Any] = {
                "message": await self._attributed(agent_name, rendered.text)
            }
            if isinstance(content, RequestCard) or self._actions_changed(
                message_ref, rendered.actions
            ):
                patch["props"] = await self._props_with_actions(
                    driver, loop, message_ref, rendered.actions
                )
            await loop.run_in_executor(
                None, driver.posts.patch_post, message_ref, patch
            )
        except Exception as error:
            failure = _as_rich_failure(
                error,
                description=(
                    f"Mattermost refused the edit to post {message_ref} in "
                    f"channel {channel_id}"
                ),
                text=rendered.plain,
            )
            if failure is None:
                raise
            raise failure from error
        self._remember_actions(message_ref, rendered.actions)

    def _actions_changed(self, message_ref: str, actions: list[dict[str, Any]]) -> bool:
        """Whether this post's buttons need rewriting, or already say this.

        A post nothing is remembered about counts as changed. Its buttons are
        unknown rather than known to be right, and the two cases this arises in
        both want the write: a bridge that has restarted since the post was
        made, and one whose memory of it has aged out under a thousand newer
        posts. The cost is one read-back per post once, against leaving a
        control on screen that no longer matches the turn behind it.

        Compared by value, which works because a button is derived entirely
        from what it is for — the same turn in the same state signs to the same
        context every time, so equality here means the post already carries
        exactly these buttons.
        """
        return self._post_actions.get(message_ref) != actions

    def _remember_actions(
        self, message_ref: str, actions: list[dict[str, Any]]
    ) -> None:
        self._post_actions.pop(message_ref, None)
        self._post_actions[message_ref] = actions
        while len(self._post_actions) > self._post_actions_max:
            self._post_actions.popitem(last=False)

    async def _props_with_actions(
        self,
        driver: Driver,
        loop: asyncio.AbstractEventLoop,
        message_ref: str,
        actions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The post's props as they should be, with its buttons set to `actions`.

        Read back first rather than written fresh. A patch replaces a post's
        props wholesale, and some of what is on them was put there by the
        Mattermost server when the post was made — the marker saying it came
        from a bot among them. Sending only the props Switch knows about would
        strip those off the card as a side effect of taking a button off it.

        No actions means the key goes, which is how a settled card loses its
        buttons: an empty list would leave an attachment on the post with
        nothing in it.
        """
        post = await loop.run_in_executor(None, driver.posts.get_post, message_ref)
        props = dict(post.get("props") or {})
        if actions:
            props[_ATTACHMENTS_PROP] = [{"actions": actions}]
        else:
            props.pop(_ATTACHMENTS_PROP, None)
        return props

    def listening(self) -> bool:
        """Whether every agent's bot has opened its socket, the sockets being
        where Mattermost delivers posts (`SupportsReadBack`). Opened once is
        enough: a socket that drops later reconnects on its own. A bot that
        failed to connect `_GIVE_UP_LISTENING_AFTER` times in a row is not
        waited for."""
        bots = {str(bot.get("user_id") or "") for bot in self._agent_bots.values()}
        with self._listening_lock:
            return bool(bots) and all(
                bot in self._listening_bots
                or self._failed_connections.get(bot, 0) >= _GIVE_UP_LISTENING_AFTER
                for bot in bots
            )

    def _connection_failed(self, bot_id: str, agent_name: str) -> None:
        with self._listening_lock:
            failed = self._failed_connections.get(bot_id, 0) + 1
            self._failed_connections[bot_id] = failed
        if failed == _GIVE_UP_LISTENING_AFTER:
            logger.warning(
                "Mattermost bot %s failed to connect %d times in a row; a "
                "read-back no longer waits for it, and posts only it would "
                "hear are missed until it connects",
                agent_name,
                failed,
            )

    async def read_back(self, since: datetime, channel_ids: Collection[str]) -> int:
        """Hand on, in order, what people posted in these channels after
        `since`, as the bots' sockets would have (`SupportsReadBack`):
        Mattermost sends nothing again to a socket that was not connected. A
        channel with no post since is not read for posts.

        What was handed on already is handed on again rather than skipped:
        it may be a live post waiting for this read-back, and a reply read
        back before it would lose its thread. A post or a command handed on
        twice is written once."""
        driver = self._admin_driver
        if driver is None:
            raise RuntimeError("Cannot read back Mattermost: adapter not started")
        loop = asyncio.get_running_loop()
        since_ms = int(since.timestamp() * 1000)

        def _read(channel_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            channel = dict(driver.channels.get_channel(channel_id))
            if int(channel.get("last_post_at") or 0) <= since_ms:
                return channel, []
            return channel, _posts_since(driver, channel_id, since_ms)

        people: dict[str, bool] = {}
        handed = 0
        for channel_id in channel_ids:
            try:
                channel, said = await loop.run_in_executor(None, _read, channel_id)
            except Exception as e:
                logger.warning(
                    "Could not read back Mattermost channel %s: %s", channel_id, e
                )
                continue
            posts = sorted(
                (post for post in said if not post.get("type")),
                key=lambda post: int(post.get("create_at") or 0),
            )
            for post in posts:
                try:
                    if not await self._said_by_a_person(post, people, loop):
                        continue
                    self._first_sighting(post.get("id", ""))
                    handing_on = await self._hand_on(
                        post,
                        mm_channel_type=str(channel.get("type") or ""),
                        channel_handle=str(channel.get("name") or ""),
                        channel_name=str(channel.get("display_name") or "") or None,
                        agent_name=None,
                    )
                    if handing_on is not None:
                        await handing_on
                        handed += 1
                except Exception:
                    logger.exception(
                        "Could not hand on Mattermost post %s read back from "
                        "channel %s",
                        post.get("id"),
                        channel_id,
                    )
        return handed

    async def _said_by_a_person(
        self,
        post: dict[str, Any],
        people: dict[str, bool],
        loop: asyncio.AbstractEventLoop,
    ) -> bool:
        """Whether a post read back was a person's, and not a bot's or an
        integration's: the bridge's own bots may not all be known here yet,
        and one of their posts handed on would come back as a person's.
        `people` keeps the answer for each sender."""
        props = post.get("props") or {}
        if str(props.get("from_webhook", "")).lower() == "true" or (
            str(props.get("from_bot", "")).lower() == "true"
        ):
            return False
        user_id = str(post.get("user_id") or "")
        if user_id in self._bridge_bot_ids or user_id == self._admin_user_id:
            return False
        if user_id not in people:
            assert self._admin_driver is not None
            user = await loop.run_in_executor(
                None, self._admin_driver.users.get_user, user_id
            )
            people[user_id] = not user.get("is_bot", False)
        return people[user_id]

    async def find_request_card(
        self,
        channel_id: str,
        thread_root_id: str | None,
        token: str,
        created_at: datetime,
        handle: str | None,
    ) -> str | None:
        """Look for a publication this bridge may already have posted.

        Asked when a post's outcome is unknown — the request timed out, or the
        process died between sending and recording the id. The answer decides
        between binding the reservation to what is there and posting a second
        copy of a card somebody is meant to answer exactly once, so a lookup
        that cannot be trusted must come back as "not found" rather than as a
        guess: `None` keeps the reservation and asks again.

        Matched on the props marker and on the post's author, because a token
        quoted back in somebody's message must not be mistaken for the post
        that carries it. `handle` is unused for the same reason it is on
        Slack: the props marker is exact, and invisible to a reader.
        """
        driver = self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            logger.warning(
                "Cannot look for the publication marked %s in channel %s: "
                "Mattermost is not connected.",
                token,
                channel_id,
            )
            return None
        since = max(0, int(created_at.timestamp() * 1000) - _RECOVERY_SKEW_MS)

        def _read() -> dict[str, Any]:
            if thread_root_id:
                return dict(driver.posts.get_thread(thread_root_id))
            return dict(
                driver.posts.get_posts_for_channel(channel_id, params={"since": since})
            )

        try:
            page = await loop.run_in_executor(None, _read)
        except Exception as e:
            logger.warning(
                "Could not read %s looking for the publication marked %s: %s.",
                f"thread {thread_root_id}"
                if thread_root_id
                else f"channel {channel_id}",
                token,
                e,
            )
            return None
        for post in (page.get("posts") or {}).values():
            if post.get("user_id") not in self._bridge_bot_ids:
                continue
            if (post.get("props") or {}).get(_PUBLICATION_PROP) != token:
                continue
            found = str(post.get("id") or "")
            if found:
                return found
        return None

    async def is_first_reply(
        self, channel_id: str, root_ref: str, message_ref: str
    ) -> bool:
        """Whether this message is the first thing said under a thread root.

        Mattermost's websocket event names the root but not the position in the
        thread, so the thread itself is the only place the answer is. Ordered
        here on `create_at` rather than trusted from the API's own `order`: a
        bare "yes" deciding a permission is not worth resting on a field whose
        direction is not part of the contract.

        Never raises. This is on the inbound path of every message, ahead of
        the relay, so an exception out of it is not a refused answer but a
        message the room never sees.
        """
        driver = self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            logger.warning(
                "Cannot read the thread under %s in %s: Mattermost is not "
                "connected. Treating %s as not the first reply.",
                root_ref,
                channel_id,
                message_ref,
            )
            return False
        try:
            thread = await loop.run_in_executor(None, driver.posts.get_thread, root_ref)
        except Exception as e:
            logger.warning(
                "Could not read the thread under %s in %s: %s. Treating %s as "
                "not the first reply.",
                root_ref,
                channel_id,
                e,
                message_ref,
            )
            return False
        replies = sorted(
            (
                post
                for post in (thread.get("posts") or {}).values()
                if post.get("id") != root_ref and not post.get("delete_at")
            ),
            key=lambda post: (post.get("create_at") or 0, str(post.get("id") or "")),
        )
        return bool(replies) and replies[0].get("id") == message_ref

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
        """Put this agent's mark on the message, or take it off.

        Per agent, because the reaction belongs to the bot that added it:
        two agents on one message are two marks, and one finishing leaves the
        other's alone. `force` is the durable publisher reconciling after a
        restart, when this process's record of what is already there is empty
        and wrong rather than empty and right.

        Raises when the mark did not happen, including when there is no bot to
        make it with. The publisher retries on that and records completion
        only once the channel actually shows what it says it shows.
        """
        await self._react_or_raise(
            agent_name, message_ref, mark=mark, on=on, force=force
        )

    async def notify_working(
        self, channel_id: str, agent_name: str, thread_root_id: str | None
    ) -> None:
        """The one-shot typing nudge, at the place the agent was asked.

        What the legacy runtime path sent as a turn opened, kept for the SDK
        one: Mattermost expires it after a few seconds, so it costs the channel
        nothing and it is the only signal that arrives before the first post.
        """
        await self._post_typing(channel_id, agent_name, thread_root_id)

    async def _mention(self, external_user_id: str | None) -> str | None:
        """`@handle` for a Mattermost user id, or None if it cannot be resolved.

        None rather than the raw id: an id printed where a handle belongs
        notifies nobody and reads as noise, and the message it decorates is
        worth sending without it.
        """
        if not external_user_id or external_user_id.startswith(
            _WEBHOOK_STAND_IN_PREFIX
        ):
            # A webhook's stand-in is nobody Mattermost can notify.
            return None
        username = await self._username_for(external_user_id)
        return f"@{username}" if username else None

    async def _username_for(self, external_user_id: str) -> str | None:
        """The handle behind a Mattermost user id, or None if it cannot be read.

        Cached because a handle is stable for the life of an account, so a hit
        saves a round trip on every redraw carrying a mention and on every
        press.
        """
        username = self._usernames.get(external_user_id)
        if username is not None:
            return username
        driver = self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            return None
        try:
            user = await loop.run_in_executor(
                None, driver.users.get_user, external_user_id
            )
        except Exception as e:
            logger.warning(
                "Could not resolve Mattermost user %s to a handle: %s",
                external_user_id,
                e,
            )
            return None
        username = str(user.get("username") or "")
        if not username:
            return None
        self._usernames[external_user_id] = username
        while len(self._usernames) > self._usernames_max:
            self._usernames.popitem(last=False)
        return username

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        if not self._admin_driver or not self._main_loop:
            logger.error("Cannot delete message: Mattermost client not connected")
            return

        try:
            await self._main_loop.run_in_executor(
                None, self._admin_driver.posts.delete_post, message_ref
            )
        except Exception as e:
            logger.error("Failed to delete Mattermost post %s: %s", message_ref, e)

    async def remove_publication(self, channel_id: str, message_ref: str) -> None:
        """Take an answered card out of the channel, or say why it is still there.

        Deleted as the admin, which is the account that may delete a post it
        did not write — the card was posted by the agent's bot, and nothing in
        the reference says which agent that was. `update_rich` can prefer the
        narrower bot because it is handed the agent's name; this is not.

        Told the post does not exist, this returns: the id came from Mattermost
        when it accepted the card, so nothing remains at it, which is what the
        caller asked for.

        Not `delete_message`, which logs and returns either way. A caller
        writing down that a card is gone must not be told success where none
        was established.
        """
        driver = self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            raise RemovalFailed("Mattermost is not connected.")
        if not message_ref.strip():
            # A blank id is a DELETE against the collection rather than a post.
            raise RemovalFailed("No Mattermost post id to delete.")

        try:
            await loop.run_in_executor(None, driver.posts.delete_post, message_ref)
        except ResourceNotFound as error:
            # Worth a line because the innocent reading — a deletion whose
            # acknowledgement we lost, or one done by hand — is not the only one.
            logger.warning(
                "Mattermost card %s was already gone when it was taken back: %s",
                message_ref,
                error,
            )
        except Exception as error:
            raise self._removal_failure(error, message_ref, channel_id) from error

    @staticmethod
    def _removal_failure(
        error: Exception, message_ref: str, channel_id: str
    ) -> Exception:
        """What a failed deletion should be reported as.

        Only a wait survives as itself. Everything else — a refusal, a server
        error, a request that never came back — becomes `RemovalFailed`,
        because the caller does the same thing with all three: keep the settled
        card, record nothing, and ask again later. The uncertainty an uncertain
        *send* has to preserve does not arise here, since asking again about a
        deletion that did land is answered with "not found".
        """
        retry_after = _throttle_delay(error)
        if retry_after is not None:
            return RichContentThrottled(retry_after=retry_after, text="")
        return RemovalFailed(
            f"Mattermost would not delete post {message_ref} in channel "
            f"{channel_id}: {error}"
        )

    # ── Typing ───────────────────────────────────────────────────────────────

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        logger.debug("Mattermost set typing: %s", is_typing)
        if not is_typing:
            return
        await self._post_typing(channel_id, sender_name, None)

    async def _post_typing(
        self, channel_id: str, sender_name: str, thread_root_id: str | None
    ) -> None:
        """Tell Mattermost the agent's bot is typing, in a thread when given one.

        Mattermost expires the indicator on its own after a few seconds, so
        this is a one-shot nudge rather than something to switch off. Without
        `parent_id` it only ever shows at the channel root, which is the wrong
        place when the agent is answering inside a thread.
        """
        bot_info = self._agent_bots.get(sender_name)
        if not bot_info:
            logger.warning("No bot info found for sender name %s", sender_name)
            return

        bot_driver = self._bot_drivers.get(sender_name)
        loop = self._main_loop
        if not bot_driver or not loop:
            logger.warning("No bot driver found for sender name %s", sender_name)
            return

        body: dict[str, str] = {"channel_id": channel_id}
        if thread_root_id is not None:
            body["parent_id"] = thread_root_id

        try:
            await loop.run_in_executor(
                None,
                bot_driver.client.make_request,
                "post",
                f"/users/{bot_info['user_id']}/typing",
                body,
            )
        except Exception as e:
            logger.debug("Failed to send MM typing for %s: %s", sender_name, e)

    # ── The eyes on the message being worked on ──────────────────────────────

    async def _react_or_raise(
        self,
        agent_name: str,
        post_id: str,
        *,
        mark: ActivityMark,
        on: bool,
        force: bool,
    ) -> None:
        """Put 👀 on the post an agent is working on, and take it off after.

        Added by the agent's own bot rather than the bridge account, so the
        reaction says *which* agent picked the message up and two agents on one
        message read as two. This is the progress signal that always works:
        unlike the status post it needs no thread, and unlike the typing
        indicator it does not expire.

        `self._marked` is this process's memory of what it has already done,
        and a restart empties it while the reactions stay in the channel.
        `force` is for the caller that knows better from the journal: skipping
        the call because the set is empty would strand a 👀 on a turn that
        ended while the bridge was down. It is remembered per reaction: a
        queued prompt that starts running loses the hourglass and keeps the
        eyes, so one cannot answer for the other.

        A failure leaves that memory alone, so the next attempt is a real
        attempt rather than one the record talks out of trying. Removing a
        reaction Mattermost says is not there is the exception: the channel is
        already in the state being asked for, and there is nothing to retry.
        """
        key = (agent_name, post_id, mark)
        if not force and on == (key in self._marked):
            return

        bot_info = self._agent_bots.get(agent_name)
        driver = self._bot_drivers.get(agent_name)
        loop = self._main_loop
        if not bot_info or driver is None or loop is None:
            raise RuntimeError(f"no connected bot for {agent_name!r}")
        user_id = bot_info["user_id"]

        if on:
            await loop.run_in_executor(
                None,
                driver.reactions.create_reaction,
                {
                    "user_id": user_id,
                    "post_id": post_id,
                    "emoji_name": _REACTION[mark],
                },
            )
            self._marked.add(key)
            return
        try:
            await loop.run_in_executor(
                None,
                driver.reactions.delete_reaction,
                user_id,
                post_id,
                _REACTION[mark],
            )
        except ResourceNotFound:
            pass
        self._marked.discard(key)

    # ── Channel creation ──────────────────────────────────────────────────────

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError("Cannot create channel: Mattermost client not connected")

        loop = self._main_loop

        if channel_type in ("group", "direct"):
            raise ValueError(
                f"Cannot create {channel_type} channels — they are initiated from the messaging platform"
            )

        mm_type = "P" if channel_type == "channel_private" else "O"
        channel_name = re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-")[:64]
        channel_id: str | None = None

        try:
            channel = await loop.run_in_executor(
                None,
                self._admin_driver.channels.create_channel,
                {
                    "team_id": self._team_id,
                    "name": channel_name,
                    "display_name": name,
                    "type": mm_type,
                    "purpose": topic,
                },
            )
            channel_id = channel["id"]
        except Exception as e:
            logger.debug(
                "Channel name '%s' taken, retrying with suffix: %s", channel_name, e
            )

        if channel_id is None:
            unique_name = f"{channel_name[:55]}-{uuid.uuid4().hex[:8]}"
            channel = await loop.run_in_executor(
                None,
                self._admin_driver.channels.create_channel,
                {
                    "team_id": self._team_id,
                    "name": unique_name,
                    "display_name": name,
                    "type": mm_type,
                    "purpose": topic,
                },
            )
            channel_id = channel["id"]

        await self._add_default_member(channel_id)
        return CreatedChannel(id=channel_id, name=channel.get("display_name") or name)

    async def retire_channel(self, external_channel_id: str) -> RetireOutcome:
        """Archive the channel: Mattermost's channel DELETE archives unless
        asked to delete permanently."""
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError("Mattermost client not connected")
        try:
            await self._main_loop.run_in_executor(
                None, self._admin_driver.channels.delete_channel, external_channel_id
            )
        except Exception as e:
            return RetireOutcome.failed(
                f"Mattermost refused to archive the channel: {e}"
            )
        return RetireOutcome(outcome="archived")

    async def _add_default_member(self, channel_id: str) -> None:
        """Add the deployment's human account to a channel we just created.

        Public channels would let them join by navigating, but private ones
        would not — and a room created by an agent names no users, so nothing
        else would ever add them. Best-effort and loudly logged: the channel and
        room already exist by this point, so failing here should not undo them,
        but it does mean a human cannot see the room.
        """
        member = self._config.default_member
        if not member:
            return
        try:
            await self.add_users_to_channel(channel_id, [member], [])
        except Exception:
            logger.exception(
                "Failed to add default member '%s' to Mattermost channel %s — "
                "the room exists but no human is in its channel",
                member,
                channel_id,
            )

    async def check_channel_usable(self, channel_id: str) -> None:
        """The channel exists, is in this connection's team, and — when it is
        private — Switch's account is in it, since that account is the one that
        adds the agents."""
        driver = self._admin_driver
        loop = self._main_loop
        if driver is None or loop is None:
            raise RuntimeError("Mattermost client not connected")
        try:
            channel = await loop.run_in_executor(
                None, driver.channels.get_channel, channel_id
            )
        except ResourceNotFound as error:
            raise ChannelNotUsable(
                f"Mattermost cannot find channel {channel_id}: {error}"
            ) from error
        except NotEnoughPermissions as error:
            raise ChannelNotUsable(
                f"Mattermost will not let Switch's account see channel "
                f"{channel_id}: {error}"
            ) from error
        except sync_requests.RequestException as error:
            # Any other refusal from Mattermost (the driver's errors are
            # requests' HTTPError) or a failed request: the platform's, not
            # the caller's. Anything else is a bug and propagates.
            raise BridgeOperationError(
                f"Mattermost would not describe channel {channel_id}: {error}"
            ) from error
        team_id = str(channel.get("team_id") or "")
        if team_id and self._team_id and team_id != self._team_id:
            raise ChannelNotUsable(
                f"Mattermost channel {channel_id} is in another team, not this "
                f"connection's team ({self._config.team_name})."
            )
        if self._to_channel_type(channel.get("type", "")) != "channel_private":
            return
        try:
            await loop.run_in_executor(
                None,
                driver.channels.get_channel_member,
                channel_id,
                self._admin_user_id,
            )
        except (ResourceNotFound, NotEnoughPermissions) as error:
            # Mattermost answers "not a member" with a 404, and may refuse to
            # say with a 403. Either way the fix is the same: add the account.
            raise ChannelNotUsable(
                f"Switch's Mattermost account is not in private channel "
                f"{channel_id}. Add it to the channel, then try again."
            ) from error
        except sync_requests.RequestException as error:
            raise BridgeOperationError(
                f"Mattermost would not say whether Switch's account is in "
                f"channel {channel_id}: {error}"
            ) from error

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError("Mattermost client not connected")
        channel = await self._main_loop.run_in_executor(
            None, self._admin_driver.channels.get_channel, channel_id
        )
        return self._to_channel_type(channel.get("type", ""))

    async def _resolve_channel_name(self, external_channel_id: str) -> str | None:
        if not external_channel_id or not self._admin_driver or not self._main_loop:
            return None
        name = self._channel_name_cache.get(external_channel_id)
        if name is None:
            try:
                channel = await self._main_loop.run_in_executor(
                    None, self._admin_driver.channels.get_channel, external_channel_id
                )
            except Exception:
                logger.warning(
                    "Failed to resolve Mattermost channel name for %s",
                    external_channel_id,
                )
                return None
            name = str(channel.get("name", ""))
            if not name:
                return None
            self._channel_name_cache[external_channel_id] = name
        return name

    async def channel_deeplink(self, external_channel_id: str) -> str | None:
        """`mattermost://<host>/<team>/channels/<name>` — opens the channel in
        the Mattermost desktop app. Mattermost channel URLs key off the channel
        *name* (slug), not its id, so resolve the name (cached) from the id."""
        name = await self._resolve_channel_name(external_channel_id)
        if not name:
            return None
        # Prefer the public URL so the link resolves in the user's client; the
        # internal `url` may be a private/tailnet address they can't reach.
        base_url = self._config.public_url or self._config.url
        host = re.sub(r"^https?://", "", base_url).rstrip("/")
        return f"mattermost://{host}/{self._config.team_name}/channels/{name}"

    async def channel_web_url(self, external_channel_id: str) -> str | None:
        """`https://<host>/<team>/channels/<name>` — web-safe link to the
        channel when the configured URL uses HTTPS."""
        name = await self._resolve_channel_name(external_channel_id)
        if not name:
            return None
        base_url = (self._config.public_url or self._config.url).rstrip("/")
        if not base_url.startswith("https://"):
            return None
        return f"{base_url}/{self._config.team_name}/channels/{name}"

    async def home_deeplink(self) -> str | None:
        """`mattermost://<host>/<team>` — the team's home in the desktop app.

        Uses `public_url` when set, for the same reason `channel_deeplink`
        does: `url` may be an address only Switch can reach. For the bundled
        deployment neither is reachable from a user's machine (`url` is the
        in-compose `http://mattermost:8065` and `public_url` is unset), so a
        client that knows where it published Mattermost should prefer its own
        origin over this."""
        base_url = self._config.public_url or self._config.url
        if not base_url or not self._config.team_name:
            return None
        host = re.sub(r"^https?://", "", base_url).rstrip("/")
        return f"mattermost://{host}/{self._config.team_name}"

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError(
                "Cannot add agents to channel: Mattermost client not connected"
            )

        logger.debug("Inviting agents %s to channel %s", agent_names, channel_id)
        loop = self._main_loop
        admin = self._admin_driver
        for agent_name in agent_names:
            try:
                bot_info = await self._adopt_agent_identity(agent_name)
            except Exception:
                logger.exception(
                    "Could not look up the Mattermost bot of agent '%s'; it is "
                    "not added to channel %s",
                    agent_name,
                    channel_id,
                )
                continue
            if not bot_info:
                logger.warning(
                    "No Mattermost bot for agent '%s', cannot add to channel",
                    agent_name,
                )
                continue
            user_id = bot_info["user_id"]
            try:
                # The bot may have been created by a process that does not
                # hold the bridge, which leaves it off the team; a channel
                # refuses anyone who is not on it. A bot already on the team
                # is added to the channel even if this is refused.
                await loop.run_in_executor(
                    None,
                    admin.teams.add_user_to_team,
                    self._team_id,
                    {"team_id": self._team_id, "user_id": user_id},
                )
            except Exception as e:
                logger.warning(
                    "Failed to add agent '%s' to the Mattermost team: %s",
                    agent_name,
                    e,
                )
            try:
                await loop.run_in_executor(
                    None,
                    admin.channels.add_user,
                    channel_id,
                    {"user_id": user_id},
                )
            except Exception as e:
                logger.warning(
                    "Failed to add agent '%s' to channel %s: %s",
                    agent_name,
                    channel_id,
                    e,
                )

    async def add_users_to_channel(
        self,
        channel_id: str,
        user_names: list[str],
        user_external_ids: list[str],
    ) -> list[str]:
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError(
                "Cannot add users to channel: Mattermost client not connected"
            )

        loop = self._main_loop
        failed: list[str] = []
        # Mattermost resolves people by username and ignores the ids, and one
        # internal caller (the default-member add) has only a name to give — so
        # walk the names and reach for a paired id only if one was supplied.
        for index, username in enumerate(user_names):
            external_id = (
                user_external_ids[index] if index < len(user_external_ids) else username
            )
            try:
                user = await loop.run_in_executor(
                    None, self._admin_driver.users.get_user_by_username, username
                )
                await loop.run_in_executor(
                    None,
                    self._admin_driver.channels.add_user,
                    channel_id,
                    {"user_id": user["id"]},
                )
            except Exception:
                logger.exception(
                    "Failed to add user '%s' to Mattermost channel %s",
                    username,
                    channel_id,
                )
                failed.append(external_id)
        return failed

    async def remove_users_from_channel(
        self, channel_id: str, user_external_ids: list[str]
    ) -> list[str]:
        """Take people out of a channel as the admin account. Someone already
        gone is success; anyone else Mattermost refuses comes back failed."""
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError(
                "Cannot remove users from channel: Mattermost client not connected"
            )
        loop = self._main_loop
        failed: list[str] = []
        for user_id in user_external_ids:
            try:
                await loop.run_in_executor(
                    None,
                    self._admin_driver.channels.remove_channel_member,
                    channel_id,
                    user_id,
                )
            except ResourceNotFound:
                continue
            except Exception:
                logger.exception(
                    "Failed to remove user %s from Mattermost channel %s",
                    user_id,
                    channel_id,
                )
                failed.append(user_id)
        return failed

    #: Members read per page when listing a channel; Mattermost's ceiling.
    _MEMBERS_PAGE = 200

    def can_list_channel_members(
        self, channel_id: str, channel_type: str | None
    ) -> bool:
        """Mattermost lists the members of every channel, as the admin account."""
        return True

    async def list_channel_members(
        self, channel_id: str, *, known_people: Collection[str] = ()
    ) -> ChannelMembers | None:
        """The people in a channel, read page by page as the admin account.

        Bots (every agent's, the bridge's, anyone else's), the admin account
        and deactivated accounts are left out. A page or a lookup that fails
        marks the listing incomplete rather than ending it, so whoever was read
        can still be added.
        """
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError("Cannot list channel members: adapter not started")
        loop = self._main_loop
        driver = self._admin_driver
        ids: list[str] = []
        complete = True
        page = 0
        try:
            while True:
                params = {"page": page, "per_page": self._MEMBERS_PAGE}
                batch = await loop.run_in_executor(
                    None,
                    functools.partial(
                        driver.channels.get_channel_members, channel_id, params=params
                    ),
                )
                ids.extend(str(m.get("user_id", "")) for m in batch if m.get("user_id"))
                if len(batch) < self._MEMBERS_PAGE:
                    break
                page += 1
        except Exception:
            logger.warning(
                "Could not list every member of Mattermost channel %s",
                channel_id,
                exc_info=True,
            )
            complete = False

        candidates = [
            user_id
            for user_id in ids
            if user_id != self._admin_user_id
            and user_id != self._admin_bot_id
            and user_id not in self._bridge_bot_ids
            and user_id not in self._bot_id_to_username
        ]
        members: dict[str, str] = {}
        for start in range(0, len(candidates), self._MEMBERS_PAGE):
            chunk = candidates[start : start + self._MEMBERS_PAGE]
            try:
                users = await loop.run_in_executor(
                    None, driver.users.get_users_by_ids, chunk
                )
            except Exception:
                logger.warning(
                    "Could not describe members of Mattermost channel %s",
                    channel_id,
                    exc_info=True,
                )
                complete = False
                continue
            for user in users:
                if user.get("is_bot") or user.get("delete_at"):
                    continue
                user_id = str(user.get("id", ""))
                if user_id:
                    members[user_id] = str(user.get("username") or user_id)
        return ChannelMembers(members=members, complete=complete)

    async def get_external_user_id(self, username: str) -> str | None:
        """Resolve a platform username to its current user id, or None if the
        user does not exist. Used to rebind a human actor's ``external_user_id`` when
        Mattermost has been rebuilt and ids changed."""
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError("Mattermost client not connected")
        try:
            user = await self._main_loop.run_in_executor(
                None, self._admin_driver.users.get_user_by_username, username
            )
            return str(user["id"])
        except ResourceNotFound:
            return None
        except sync_requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            logger.exception("Failed to resolve Mattermost user ID for '%s'", username)
            raise
        except Exception:
            logger.exception("Failed to resolve Mattermost user ID for '%s'", username)
            raise

    # ── Agent identity ───────────────────────────────────────────────────────

    async def create_agent_identity(self, agent: AgentIdentity) -> None:
        # The Mattermost calls inside yield, so two overlapping registrations
        # of one agent would each mint a token and open a second socket.
        async with self._identity_locks.setdefault(agent.agent_id, asyncio.Lock()):
            await self._create_agent_identity(agent.name, agent.description)

    async def check_agent_identity_name(self, agent_id: str, new_name: str) -> None:
        if not self._admin_driver or not self._main_loop:
            return
        # The plural lookup answers an empty list for a free username, where
        # the singular one answers 404 and the driver logs it as an error.
        users = await self._main_loop.run_in_executor(
            None, self._admin_driver.users.get_users_by_usernames, [new_name]
        )
        for user in users or []:
            user_id = str(user.get("id", ""))
            if not user_id or user_id in self._bot_id_to_username:
                continue
            raise AgentIdentityConflict(
                f"The Mattermost username '{new_name}' is already used by an "
                "account that is not a Switch agent. Pick another name."
            )

    async def rename_agent_identity(self, old_name: str, agent: AgentIdentity) -> None:
        """Rename the agent's bot in place: same account, new username.

        The username is the routing handle here, so it must follow the agent's
        name. Keeping the account keeps its channel memberships, its posts and
        its token, so nothing has to be re-provisioned."""
        async with self._identity_locks.setdefault(agent.agent_id, asyncio.Lock()):
            if not self._admin_driver or not self._main_loop:
                raise RuntimeError(
                    f"Cannot rename agent identity '{old_name}': adapter not started"
                )
            async with AsyncExitStack() as held:
                # Both names: a channel add for either must not adopt the bot
                # while it moves from one to the other.
                for name in sorted({old_name, agent.name}):
                    await held.enter_async_context(
                        self._bot_setup_locks.setdefault(name, asyncio.Lock())
                    )
                set_up = await self._rename_agent_identity_locked(old_name, agent)
            if set_up is not None:
                await self._after_bot_set_up(agent.name, set_up)

    async def _rename_agent_identity_locked(
        self, old_name: str, agent: AgentIdentity
    ) -> str | None:
        """With both names' setup locks held. The id of a bot this set up
        under the new name, or None if it moved one already set up."""
        bot = self._agent_bots.get(old_name)
        bot_id = str(bot["bot_id"]) if bot else None
        if not self._listening:
            # The process holding the bridge renames the same account in
            # place; this copy only follows it under the new name. It never
            # creates one: the holder may not have renamed it yet, and a bot
            # made under the new name meanwhile would be a second account.
            self._agent_bots.pop(old_name, None)
            if bot is not None and bot_id is not None:
                self._agent_bots[agent.name] = {**bot, "username": agent.name}
                self._bot_id_to_username[bot_id] = agent.name
                return None
            existing = await self._find_existing_bot(
                agent.name, revive=False
            ) or await self._find_existing_bot(old_name, revive=False)
            if existing is None:
                return None
            found = str(existing["user_id"])
            await self._set_up_bot(agent.name, found)
            return found
        if bot_id is None:
            existing = await self._find_existing_bot(old_name, revive=True)
            bot_id = str(existing["user_id"]) if existing else None
        if bot_id is None:
            return await self._create_agent_identity_locked(
                agent.name, agent.description
            )

        label = (await self.agent_rendering(agent.name)).field_label
        await self._mm_api(
            "put",
            f"/bots/{bot_id}",
            {"username": agent.name, "display_name": label},
        )
        self._bot_id_to_username[bot_id] = agent.name
        logger.info(
            "Renamed Mattermost bot %s from %s to %s", bot_id, old_name, agent.name
        )
        if bot is None:
            # Found by its old username but never provisioned in this run:
            # adopt it under the new one, which gives it its token and
            # socket like any other agent's bot.
            return await self._create_agent_identity_locked(
                agent.name, agent.description
            )
        self._agent_bots[agent.name] = {**bot, "username": agent.name}
        self._agent_bots.pop(old_name, None)
        driver = self._bot_drivers.pop(old_name, None)
        if driver is not None:
            self._bot_drivers[agent.name] = driver
        stop = self._ws_stops.pop(old_name, None)
        if stop is not None:
            self._ws_stops[agent.name] = stop
        return None

    async def update_agent_identity(self, agent: AgentIdentity) -> None:
        """Show the agent's new display name on its bot."""
        bot = self._agent_bots.get(agent.name)
        if bot is None or not self._listening:
            return
        label = (await self.agent_rendering(agent.name)).field_label
        await self._mm_api("put", f"/bots/{bot['bot_id']}", {"display_name": label})

    async def _create_agent_identity(
        self, agent_name: str, agent_description: str
    ) -> None:
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError(
                f"Cannot create agent identity '{agent_name}': adapter not started"
            )
        async with self._bot_setup_locks.setdefault(agent_name, asyncio.Lock()):
            set_up = await self._create_agent_identity_locked(
                agent_name, agent_description
            )
        if set_up is not None:
            await self._after_bot_set_up(agent_name, set_up)

    async def _create_agent_identity_locked(
        self, agent_name: str, agent_description: str
    ) -> str | None:
        """With the name's setup lock held. The id of the bot this set up, or
        None if it was set up already or could not be created."""
        if agent_name in self._agent_bots:
            return None
        label = await self._agent_label(agent_name)
        existing = await self._find_existing_bot(agent_name, revive=True)
        if existing:
            bot_id = await self._own_existing_bot(agent_name, existing, label)
        else:
            created = await self._create_bot(agent_name, agent_description, label)
            if created is None:
                return None
            bot_id = created
        await self._set_up_bot(agent_name, bot_id)
        return bot_id

    async def _adopt_agent_identity(self, agent_name: str) -> dict[str, str] | None:
        """The agent's bot, set up in this process if it exists on Mattermost
        and this process has not set it up yet; None if there is none.

        A room can be created here moments after its agent was registered on
        another process, before this one has heard of the agent. The bot is
        then adopted as registration here would have adopted it, rather than
        the agent being left out of the channel. Never creates a bot: that
        needs the agent's description, which registration gives."""
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError(
                f"Cannot adopt agent identity '{agent_name}': adapter not started"
            )
        async with self._bot_setup_locks.setdefault(agent_name, asyncio.Lock()):
            bot = self._agent_bots.get(agent_name)
            if bot is not None:
                return bot
            # A deactivated bot is left so: reviving one is registration's
            # call, and a stale room membership must not undo a deletion.
            existing = await self._find_existing_bot(agent_name, revive=False)
            if existing is None:
                return None
            label = await self._agent_label(agent_name)
            bot_id = await self._own_existing_bot(agent_name, existing, label)
            await self._set_up_bot(agent_name, bot_id)
        await self._after_bot_set_up(agent_name, bot_id)
        return self._agent_bots.get(agent_name)

    async def _after_bot_set_up(self, agent_name: str, bot_id: str) -> None:
        """Outside the bot's setup lock: bridging a channel adds the room's
        agents to it, this one among them, which takes the lock again."""
        if self._listening and agent_name in self._agent_bots:
            await self._bridge_channels_already_joined(agent_name, bot_id)

    async def _sender_driver(self, agent_name: str) -> Driver | None:
        """The driver that posts as the agent's bot, adopting the bot first
        where this process holds the bridge and has not set it up yet.

        A process that takes the bridge over sets up its agents' bots in the
        background while its workspace consumer already relays, so the first
        message it relays for an agent can come before that agent's bot.

        None when there is no bot, or looking for it failed; each caller then
        posts as the admin account or refuses as it would without one."""
        driver = self._bot_drivers.get(agent_name)
        if driver is not None or not self._listening:
            return driver
        if time.monotonic() < self._no_bot_until.get(agent_name, 0.0):
            return None
        try:
            bot = await self._adopt_agent_identity(agent_name)
        except Exception:
            logger.warning(
                "Could not set up the Mattermost bot of agent %r to send as it",
                agent_name,
                exc_info=True,
            )
            return None
        if bot is None:
            self._no_bot_until[agent_name] = time.monotonic() + _NO_BOT_RECHECK_SECONDS
        return self._bot_drivers.get(agent_name)

    async def _agent_label(self, agent_name: str) -> str:
        # The username is the routing handle — the mention, the member-list key
        # and the key this adapter adopts a bot back by — so it stays the
        # identifier. Only the bot's own display name carries the label.
        label = (await self.agent_rendering(agent_name)).field_label
        if label != agent_name:
            await self._warn_once_if_display_names_are_hidden()
        return label

    async def _own_existing_bot(
        self, agent_name: str, existing: dict[str, Any], label: str
    ) -> str:
        bot_id = str(existing["user_id"])
        if existing.get("display_name") != label and self._listening:
            try:
                await self._mm_api("put", f"/bots/{bot_id}", {"display_name": label})
            except Exception as e:
                logger.exception(
                    "Failed to update the display name of Mattermost bot %s: %s",
                    agent_name,
                    e,
                )
        return bot_id

    async def _create_bot(
        self, agent_name: str, agent_description: str, label: str
    ) -> str | None:
        """Create the agent's bot and return its id, or the id of the one
        another process created a moment before; None, logged, if Mattermost
        refused it and no such bot appears. Any other failure is raised."""
        try:
            # Every switch-core process provisions its copy of the bridge, so
            # two may create the same bot at once; the one refused adopts it.
            with refusals_expected(400):
                bot = await self._mm_api(
                    "post",
                    "/bots",
                    {
                        "username": agent_name,
                        "display_name": label,
                        "description": f"Switch agent: {agent_description}",
                    },
                )
            return str(bot["user_id"])
        except InvalidOrMissingParameters as refused:
            # Mattermost takes the username before the bot is listed, so the
            # other process's bot can be missing from the list for a moment.
            for _ in range(_CREATED_BOT_LOOKUPS):
                try:
                    created = await self._find_existing_bot(agent_name, revive=True)
                except Exception as e:
                    raise RuntimeError(
                        f"Mattermost refused to create bot {agent_name} "
                        f"({refused}), and looking for the one that may exist "
                        f"failed: {e}"
                    ) from e
                if created is not None:
                    return str(created["user_id"])
                await asyncio.sleep(_CREATED_BOT_LOOKUP_PAUSE_SECONDS)
            logger.error("Failed to create Mattermost bot %s: %s", agent_name, refused)
            return None

    async def _set_up_bot(self, agent_name: str, bot_id: str) -> None:
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError(
                f"Cannot set up agent identity '{agent_name}': adapter not started"
            )
        loop = self._main_loop
        if not self._listening:
            # Known by id, for mentions and for telling its posts from people's.
            # The process holding the bridge posts as the bot and listens on
            # its socket.
            self._agent_bots[agent_name] = {
                "bot_id": bot_id,
                "user_id": bot_id,
                "username": agent_name,
            }
            self._bridge_bot_ids.add(bot_id)
            self._bot_id_to_username[bot_id] = agent_name
            logger.info("Found Mattermost bot identity %s (quiet)", agent_name)
            return

        token_description = self._agent_bot_token_description()
        try:
            token_resp = await self._mm_api(
                "post",
                f"/users/{bot_id}/tokens",
                {"description": token_description},
            )
            token: str = str(token_resp["token"])
            token_id = str(token_resp["id"])
        except Exception as e:
            logger.exception("Failed to create token for bot %s: %s", agent_name, e)
            return
        await self._revoke_other_switch_tokens(bot_id, token_description, keep=token_id)

        self._agent_bots[agent_name] = {
            "bot_id": bot_id,
            "user_id": bot_id,
            "token": token,
            "token_id": token_id,
            "username": agent_name,
        }
        self._bridge_bot_ids.add(bot_id)
        self._bot_id_to_username[bot_id] = agent_name

        await self._set_bot_icon(bot_id, agent_name)

        bot_driver = self._create_driver(token=token)
        await loop.run_in_executor(None, bot_driver.login)
        self._bot_drivers[agent_name] = bot_driver

        try:
            await loop.run_in_executor(
                None,
                self._admin_driver.teams.add_user_to_team,
                self._team_id,
                {"team_id": self._team_id, "user_id": bot_id},
            )
        except Exception as e:
            # Its channels refuse it until it is on the team.
            logger.warning(
                "Failed to add Mattermost bot %s to the team: %s", agent_name, e
            )

        async def handle(event_data: str) -> None:
            # Read per event: a rename moves the bot to a new name while this
            # socket keeps running.
            await self._ws_handler(
                event_data, self._bot_id_to_username.get(bot_id, agent_name)
            )

        self._open_bot_socket(agent_name, bot_id, bot_driver, handle)

        logger.info("Created Mattermost bot identity: %s", agent_name)

    def _open_bot_socket(
        self,
        key: str,
        bot_id: str,
        driver: Driver,
        handle: Callable[[str], Awaitable[None]],
    ) -> None:
        """Hold `driver`'s websocket open on a thread of its own, reconnecting
        when it drops, and hand each event to `handle`, until
        `_close_bot_socket(key)`. `key` names the socket in `_ws_stops`."""
        stopped = threading.Event()
        self._ws_stops[key] = stopped

        def _run_ws() -> None:
            async def _handler(event_data: str) -> None:
                if stopped.is_set():
                    return
                await handle(event_data)

            if stopped.wait(1):
                return
            backoff = 2
            while not stopped.is_set():
                # `init_websocket` is synchronous: it runs the thread's current
                # loop until the socket closes, so each connection gets a loop
                # of its own, closed with it.
                ws_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(ws_loop)
                try:
                    driver.init_websocket(_handler)
                except Exception as e:
                    reason = str(e)
                    backoff_next = min(backoff * 2, 30)
                    self._connection_failed(bot_id, key)
                else:
                    # It returns only once an established connection closed.
                    reason = "connection closed"
                    backoff, backoff_next = 2, 2
                finally:
                    _close_loop(ws_loop)
                if stopped.is_set():
                    break
                logger.debug(
                    "WebSocket for %s disconnected: %s, retrying in %ds",
                    key,
                    reason,
                    backoff,
                )
                stopped.wait(backoff)
                backoff = backoff_next

        threading.Thread(target=_run_ws, daemon=True, name=f"mm-ws-{key}").start()

    async def _bridge_channels_already_joined(
        self, agent_name: str, bot_id: str
    ) -> None:
        """Bridge the channels this bot is a member of but was never seen joining.

        A bot cannot witness its own joins: its websocket opens only after it has
        been added to the team, by which point Mattermost has already put it in
        the team's default channels. Those joins are therefore noticed only if
        some *other* agent's socket happens to be listening, which means the
        first agent on an instance bridges nothing at all and a later one drags
        the backlog in with it. Ask Mattermost outright instead of waiting to
        overhear it.

        Also runs for every known agent on startup, so a channel joined while the
        bridge was down is picked up rather than waiting for the next message in
        it, and a bot that could not be taken out of Off-Topic last time is
        taken out now.
        """
        loop = self._main_loop
        if self._on_agent_joined is None or self._admin_driver is None or loop is None:
            return
        try:
            channels = await loop.run_in_executor(
                None,
                self._admin_driver.channels.get_channels_for_user,
                bot_id,
                self._team_id,
            )
        except Exception:
            logger.exception(
                "Could not list Mattermost channels for agent %s", agent_name
            )
            return

        for channel in channels or []:
            channel_id = str(channel.get("id", ""))
            mm_type = str(channel.get("type", ""))
            if not channel_id or mm_type not in _JOINABLE_MM_CHANNEL_TYPES:
                continue
            if self._unconnected_team_default(channel_id, str(channel.get("name", ""))):
                await self._leave_team_default(channel, agent_name, bot_id)
                continue
            try:
                await self._on_agent_joined(
                    InboundAgentJoin(
                        channel_id=channel_id,
                        channel_type=self._to_channel_type(mm_type),
                        agent_name=agent_name,
                        channel_name=str(channel.get("display_name", "")) or None,
                    )
                )
            except Exception:
                # One channel that cannot be bridged is not a reason to abandon
                # the rest, nor to fail the agent's registration.
                logger.exception(
                    "Could not bridge Mattermost channel %s for agent %s",
                    channel_id,
                    agent_name,
                )

    def _unconnected_team_default(self, channel_id: str, channel_name: str) -> bool:
        """Whether this is one of the team's default channels with no room
        connected to it, which a bot's membership must not bridge."""
        return (
            channel_name in _TEAM_DEFAULT_CHANNELS
            and channel_id not in self._bridged_channel_ids()
        )

    async def _leave_team_default(
        self, channel: dict[str, Any], agent_name: str, bot_id: str
    ) -> None:
        """Take an agent's bot out of a default channel nobody connected.

        Mattermost put it there when it was added to the team. Leaving keeps
        the channel's chatter off the bot's socket; whether the channel is
        bridged does not depend on it, since a default channel with no room
        bridges nothing whoever is in it (`_unconnected_team_default`). So a
        leave that fails is tried again the next time the bridge starts, and
        meanwhile nothing is bridged. Town Square cannot be left, so the bot
        stays in it. Either is connected by a room made for it in Switch, or a
        `!` command such as `!invite-agent` run in it.
        """
        channel_id = str(channel.get("id", ""))
        label = str(channel.get("display_name", "")) or channel_id
        if channel.get("name") == _TOWN_SQUARE:
            logger.debug(
                "Not bridging %s for agent %s: Mattermost keeps every team member "
                "in it, and no room is connected to it",
                label,
                agent_name,
            )
            return
        loop = self._main_loop
        if loop is None or self._admin_driver is None:
            raise RuntimeError("Cannot leave a channel: adapter not started")
        try:
            await loop.run_in_executor(
                None,
                self._admin_driver.channels.remove_channel_member,
                channel_id,
                bot_id,
            )
        except Exception as e:
            logger.warning(
                "Could not take agent %s's bot out of %s, which Mattermost put it "
                "in when it joined the team (%s). The channel is not bridged, and "
                "leaving it is tried again when the bridge next starts.",
                agent_name,
                label,
                e,
            )
            return
        logger.info(
            "Took agent %s's bot out of %s, which Mattermost put it in when it "
            "joined the team and no room is connected to. Run a ! command such "
            "as !invite-agent in the channel to bridge it.",
            agent_name,
            label,
        )

    async def _ensure_admin_bot(self) -> None:
        """Provision the dedicated Switch Admin bot used to post admin/system
        messages in regular channels. Idempotent — reuses an existing bot."""
        loop = self._main_loop
        if loop is None or self._admin_driver is None:
            return
        username = "switch-admin"
        try:
            existing = await self._find_existing_bot(username, revive=True)
        except Exception:
            # Not a reason to keep the bridge down: it carries messages
            # without it, and only admin notices go unposted.
            logger.exception(
                "Could not look up the Switch Admin bot; admin notices are not "
                "posted until the bridge starts again"
            )
            return
        if existing:
            bot_id = str(existing["user_id"])
        elif not self._listening:
            # Created by the process holding the bridge; this one posts no
            # notices.
            return
        else:
            try:
                bot = await self._mm_api(
                    "post",
                    "/bots",
                    {
                        "username": username,
                        "display_name": "Switch",
                        "description": "Switch system / admin notices",
                    },
                )
                bot_id = str(bot["user_id"])
            except Exception:
                logger.exception("Failed to create Switch Admin bot")
                return
        if not self._listening:
            self._admin_bot_id = bot_id
            self._bridge_bot_ids.add(bot_id)
            return
        token_description = self._admin_bot_token_description()
        try:
            token_resp = await self._mm_api(
                "post",
                f"/users/{bot_id}/tokens",
                {"description": token_description},
            )
            token = str(token_resp["token"])
            self._admin_bot_token_id = str(token_resp["id"])
        except Exception:
            logger.exception("Failed to create token for Switch Admin bot")
            return
        await self._revoke_other_switch_tokens(
            bot_id, token_description, keep=self._admin_bot_token_id
        )

        self._admin_bot_id = bot_id
        self._bridge_bot_ids.add(bot_id)

        driver = self._create_driver(token=token)
        await loop.run_in_executor(None, driver.login)
        self._admin_bot_driver = driver

        try:
            await loop.run_in_executor(
                None,
                self._admin_driver.teams.add_user_to_team,
                self._team_id,
                {"team_id": self._team_id, "user_id": bot_id},
            )
        except Exception:
            pass

        self._open_bot_socket(
            _SWITCH_BOT_SOCKET, bot_id, driver, self._switch_bot_event
        )
        logger.info("Created Switch Admin bot identity")

    async def _ensure_admin_bot_in_channel(self, channel_id: str) -> None:
        """Add the Switch Admin bot to a channel so it can post there. A bot
        must be a member to post; this is idempotent (a re-add is a no-op)."""
        if (
            self._admin_bot_id is None
            or self._admin_driver is None
            or self._main_loop is None
        ):
            return
        try:
            await self._main_loop.run_in_executor(
                None,
                self._admin_driver.channels.add_user,
                channel_id,
                {"user_id": self._admin_bot_id},
            )
        except Exception:
            # Already a member, or a transient error — the post attempt that
            # follows will surface a real failure.
            pass

    async def remove_agent_identity(self, agent: AgentIdentity) -> None:
        self._close_bot_socket(agent.name)
        bot = self._agent_bots.pop(agent.name, None)
        self._bot_drivers.pop(agent.name, None)
        if bot is not None and "token_id" in bot:
            await self._revoke_token(bot["token_id"])

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        if not self._admin_driver or not self._main_loop:
            raise RuntimeError("Cannot resolve channel agents: adapter not started")

        members = await self._main_loop.run_in_executor(
            None, self._admin_driver.channels.get_channel_members, channel_id
        )
        agent_names = []
        for member in members:
            member_id = member.get("user_id", "")
            bot_name = self._bot_id_to_username.get(member_id)
            if bot_name:
                agent_names.append(bot_name)
        return agent_names

    async def _read_name_display_setting(self) -> str | None:
        """`TeamSettings.TeammateNameDisplay`, read at most once per run.

        None when the read could not answer — the server config is readable
        only by a system admin, and an agent's bot is worth having either
        way, so the caller reports the blind spot instead of failing on it."""
        if self._name_display_read:
            return self._name_display_setting
        self._name_display_read = True
        try:
            config = await self._mm_api("get", "/config")
            setting = (config.get("TeamSettings") or {}).get("TeammateNameDisplay")
        except Exception as e:
            logger.warning(
                "Could not read the Mattermost server config (%s), so whether "
                "agent display names are rendered on this server is unknown",
                e,
            )
            return None
        if not isinstance(setting, str):
            logger.warning(
                "The Mattermost server config carries no "
                "TeamSettings.TeammateNameDisplay, so whether agent display "
                "names are rendered on this server is unknown"
            )
            return None
        self._name_display_setting = setting
        return setting

    async def _warn_once_if_display_names_are_hidden(self) -> None:
        """Say so when this server will store an agent's display name and show
        nobody. Mattermost renders a bot under its username unless the server
        is told otherwise, so a display name Switch sets can be invisible with
        nothing about the write itself failing."""
        if self._name_display_warned:
            return
        setting = await self._read_name_display_setting()
        if setting is None or setting in _NAME_DISPLAY_SHOWS_LABEL:
            return
        self._name_display_warned = True
        logger.warning(
            "Mattermost TeamSettings.TeammateNameDisplay is '%s', so agent "
            "display names will not appear in the post header on this server, "
            "only in the label leading each post's text — set it to "
            "'full_name' or 'nickname_full_name' to render them there too",
            setting,
        )

    # ── Bot icons ────────────────────────────────────────────────────────────

    async def _fetch_icon(self, url: str) -> bytes | None:
        """The icon's bytes, or None if it is larger than the ceiling."""
        async with guarded_async_client(
            self.outbound_policy, follow_redirects=False, timeout=10.0
        ) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_BOT_ICON_BYTES:
                        return None
                    chunks.append(chunk)
        return b"".join(chunks)

    async def _set_bot_icon(self, bot_id: str, agent_name: str) -> None:
        if not self._admin_driver or not self._main_loop:
            logger.error("[BOT-ICON] skipping %s: no driver or loop", agent_name)
            return
        driver = self._admin_driver
        try:
            url = await self.agent_icon_url(agent_name)
            if url is None:
                # Nothing is uploaded, so the bot keeps the image it has: the
                # default for a new bot, or whatever an earlier start set.
                logger.debug(
                    "[BOT-ICON] no icon to send for %s; leaving the bot's current image",
                    agent_name,
                )
                return
            logger.debug("[BOT-ICON] fetching avatar for %s", agent_name)
            # This is the one place Switch dereferences an agent's icon URL
            # rather than handing it to a platform, so the fetch is bounded:
            # only addresses the outbound policy allows, checked as the
            # connection is made (validation at write time cannot see what a
            # name resolves to later), no redirects, and a size ceiling
            # enforced while reading rather than after.
            try:
                image_bytes = await self._fetch_icon(url)
            except httpx.HTTPError as e:
                # The icon host is usually a third-party avatar service; the bot
                # works without its image, so an unreachable host is degraded, not broken.
                logger.warning(
                    "[BOT-ICON] could not fetch the icon for %s from %s (%s: %s); "
                    "leaving the bot's current image",
                    agent_name,
                    urlsplit(url).hostname,
                    type(e).__name__,
                    e,
                )
                return
            if image_bytes is None:
                logger.error(
                    "[BOT-ICON] icon for %s is over the %d byte limit — "
                    "leaving the current icon in place",
                    agent_name,
                    _MAX_BOT_ICON_BYTES,
                )
                return
            logger.debug(
                "[BOT-ICON] fetched %d bytes for %s", len(image_bytes), agent_name
            )

            def _upload(data: bytes = image_bytes) -> None:
                base_url = driver.client.url
                token = driver.client.token
                upload_url = f"{base_url}/users/{bot_id}/image"
                r = sync_requests.post(
                    upload_url,
                    headers={"Authorization": f"Bearer {token}"},
                    files={"image": ("icon.png", data, "image/png")},
                    allow_redirects=False,
                    timeout=_MM_REQUEST_TIMEOUT_SECONDS,
                )
                if not r.ok:
                    logger.error(
                        "[BOT-ICON] upload failed for %s: %s %s",
                        bot_id,
                        r.status_code,
                        r.text[:200],
                    )
                r.raise_for_status()

            await self._main_loop.run_in_executor(None, _upload)
            logger.debug(
                "[BOT-ICON] uploaded icon for %s (bot_id=%s)", agent_name, bot_id
            )
        except Exception:
            logger.exception("[BOT-ICON] failed to set icon for %s", agent_name)

    # ── Translation ──────────────────────────────────────────────────────────

    def _render_outbound(self, content: str) -> str:
        return re.sub(r"@(\w+):\S+", r"@\1", content)

    def translate_inbound(self, raw_message: str) -> str:
        return raw_message

    # ── WebSocket handling ───────────────────────────────────────────────────

    def _first_sighting(self, post_id: str) -> bool:
        """Whether this post is new to the bridge. Every agent's bot holds a
        socket of its own, so a post in a channel several of them are in
        arrives once per bot."""
        with self._seen_lock:
            if post_id in self._seen_post_ids:
                return False
            self._seen_post_ids[post_id] = None
            if len(self._seen_post_ids) > self._seen_post_ids_max:
                self._seen_post_ids.popitem(last=False)
            return True

    async def _handle_display_name_change(self, post: dict[str, Any]) -> None:
        """Mattermost posts a system line into a channel whose display name
        changed, carrying the old and the new one. The display name is what
        a room adopted from the channel is named after, so it is what the room
        follows. Runs on a bot's socket loop, so the bridge is handed the
        rename on the main loop, as a message is."""
        if not self._first_sighting(post.get("id", "")):
            return
        props = post.get("props") or {}
        channel_id = str(post.get("channel_id") or "")
        new_name = str(props.get("new_displayname") or "")
        if not channel_id or not new_name:
            logger.warning(
                "Mattermost display-name change without a channel or a new "
                "name, skipping post %s",
                post.get("id"),
            )
            return
        loop = self._main_loop
        if loop is None:
            raise RuntimeError("Cannot handle a channel rename: adapter not started")
        if self._on_channel_named is not None:
            self._dispatch(
                self._on_channel_named(
                    channel_id, str(props.get("old_displayname") or ""), new_name
                ),
                loop,
            )

    async def _switch_bot_event(self, event_data: str) -> None:
        """An event on the Switch bot's own socket.

        A person adding the bot to a channel is Switch being added to it, as
        adding the app is on other platforms (`_switch_added`). Otherwise the
        bot hears what an agent's bot hears, which in a channel with no agent
        in it is the only way a post reaches Switch, a typed `!invite-agent`
        among them. A post several sockets hear is handed on once
        (`_first_sighting`). A direct or group message to the bot is no
        conversation with any agent, and is not handed on."""
        try:
            event = json.loads(event_data)
        except (json.JSONDecodeError, TypeError):
            return
        if event.get("event") == "posted":
            data: dict[str, Any] = event.get("data") or {}
            if data.get("channel_type") in ("D", "G"):
                return
            try:
                post = json.loads(data.get("post") or "")
            except (json.JSONDecodeError, TypeError):
                return
            if isinstance(post, dict) and post.get("type") == "system_add_to_channel":
                await self._switch_added(post, data)
                return
        await self._ws_handler(event_data, None)

    async def _switch_added(self, post: dict[str, Any], data: dict[str, Any]) -> None:
        """Mattermost's line saying someone added the Switch bot to a channel:
        Switch joined it (`InboundAppJoin`), added by that person.

        Switch adds its bot itself, as the admin, to a channel it is about to
        post a notice in; that is no one adding Switch, and nor is a team's
        default channel, which Mattermost puts every account in."""
        props = post.get("props") or {}
        actor = str(props.get("userId") or "")
        channel_id = str(post.get("channel_id") or "")
        if (
            str(props.get("addedUserId") or "") != self._admin_bot_id
            or not actor
            or not channel_id
            or actor == self._admin_user_id
            or actor in self._bridge_bot_ids
            or self._on_app_joined is None
            or self._unconnected_team_default(
                channel_id, str(data.get("channel_name", ""))
            )
            or not self._first_sighting(str(post.get("id") or ""))
        ):
            return
        loop = self._main_loop
        if loop is None:
            raise RuntimeError(
                "Cannot handle the Switch bot's join: adapter not started"
            )
        logger.info(
            "The Switch bot was added to Mattermost channel %s by %s",
            channel_id,
            actor,
        )
        self._dispatch(
            self._on_app_joined(
                InboundAppJoin(
                    channel_id=channel_id,
                    channel_type=self._to_channel_type(
                        str(data.get("channel_type", ""))
                    ),
                    channel_name=str(data.get("channel_display_name", "")) or None,
                    added_by_external_user_id=actor,
                )
            ),
            loop,
        )

    async def _ws_handler(self, event_data: str, agent_name: str | None) -> None:
        try:
            event = json.loads(event_data)
        except (json.JSONDecodeError, TypeError):
            return

        event_type = event.get("event")
        if event_type in ("posted", "user_added") and not self.still_holds():
            logger.warning(
                "Dropped a Mattermost %s event that reached bot %s's socket "
                "after this process stopped being sure it holds the bridge: "
                "the process that holds it now handles what it sees",
                event_type,
                agent_name,
            )
            return

        if event_type == "hello":
            # The socket is open: Mattermost greets each one as it does.
            bot_id = str((event.get("broadcast") or {}).get("user_id") or "")
            with self._listening_lock:
                self._listening_bots.add(bot_id)
                self._failed_connections.pop(bot_id, None)
            return

        if event_type == "user_added":
            await self._handle_user_added(event)
            return

        if event_type == "user_removed":
            await self._handle_user_removed(event)
            return

        if event_type in ("post_deleted", "post_edited"):
            self._handle_post_takeback(event_type, event)
            return

        if event_type == "channel_deleted":
            self._handle_channel_deleted(event)
            return

        if event_type in ("reaction_added", "reaction_removed"):
            self._handle_reaction(event, added=event_type == "reaction_added")
            return

        if event_type != "posted":
            return

        data = event.get("data", {})
        post_str = data.get("post")
        if not post_str:
            return

        try:
            post = json.loads(post_str)
        except (json.JSONDecodeError, TypeError):
            return

        user_id = post.get("user_id", "")
        post_type = post.get("type", "")
        if post_type == "system_displayname_change":
            await self._handle_display_name_change(post)
            return
        if post_type:
            return

        if user_id in self._bridge_bot_ids or user_id == self._admin_user_id:
            return

        if not self._first_sighting(post.get("id", "")):
            return

        loop = self._main_loop
        if loop is None:
            raise RuntimeError("Cannot handle posted event: adapter not started")
        handing_on = await self._hand_on(
            post,
            mm_channel_type=data.get("channel_type", ""),
            channel_handle=str(data.get("channel_name", "")),
            channel_name=str(data.get("channel_display_name", "")) or None,
            agent_name=agent_name,
        )
        if handing_on is not None:
            self._dispatch(handing_on, loop)

    async def _hand_on(
        self,
        post: dict[str, Any],
        *,
        mm_channel_type: str,
        channel_handle: str,
        channel_name: str | None,
        agent_name: str | None,
    ) -> Coroutine[Any, Any, None] | None:
        """What handing a person's post on to the bridge is, for the caller
        to run where it runs the bridge's work: a command, or a message with
        its files. Its sender is looked up on the loop this runs on. None
        when there is no handler for it."""
        if self._admin_driver is None:
            raise RuntimeError("Cannot handle posted event: adapter not started")
        user_id = post.get("user_id", "")
        post_id = post.get("id", "")
        channel_id = post.get("channel_id", "")
        message = post.get("message", "")
        if not message.strip().startswith("!") and self._unconnected_team_default(
            channel_id, channel_handle
        ):
            # A bot is in the team's default channels whether or not anyone
            # wanted it there: always Town Square, and Off-Topic until it is
            # taken out, which can fail. Chatter there makes no room. A `!`
            # command is someone talking to Switch, and connects it the way it
            # would any channel.
            return None
        # Mattermost sets root_id to the thread root for replies, "" otherwise.
        root_id = post.get("root_id", "") or None

        ws_loop = asyncio.get_event_loop()
        user_is_bot = False
        try:
            user = await ws_loop.run_in_executor(
                None, self._admin_driver.users.get_user, user_id
            )
            username: str = user.get("username", user_id)
            user_is_bot = bool(user.get("is_bot", False))
        except Exception:
            logger.exception("Failed to resolve Mattermost user %s", user_id)
            username = user_id
        props = post.get("props") or {}
        from_webhook = str(props.get("from_webhook", "")).lower() == "true"
        # An integration rather than a person: an incoming webhook, or a bot
        # account other than the bridge's own (those never reach here).
        sender_is_app = (
            from_webhook
            or user_is_bot
            or str(props.get("from_bot", "")).lower() == "true"
        )
        if from_webhook:
            # An incoming webhook's post (or a custom slash command's reply)
            # carries the user id of whoever set the integration up, though
            # anyone holding its URL may have sent it. It is the integration
            # talking, not that person, so it goes under a stand-in of its own
            # that no link and no owner rule can match (CHOO-3881). One per
            # person, named after them, since every webhook they set up posts
            # under their id and the name a post gives itself is the sender's
            # to choose.
            user_id = f"{_WEBHOOK_STAND_IN_PREFIX}{user_id}"
            username = f"{username}'s webhook"

        channel_type = self._to_channel_type(mm_channel_type)
        stripped = message.strip()

        logger.debug(
            "[MM-INBOUND] post_id=%s channel=%s user=%s msg=%s",
            post_id,
            channel_id,
            username,
            message[:80],
        )

        if stripped.startswith("!") and self._on_command:
            parts = stripped.split(None, 1)
            command = parts[0].lstrip("!")
            args = parts[1].strip() if len(parts) > 1 else ""
            return self._on_command(  # type: ignore[return-value]
                InboundCommand(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=user_id,
                    sender_name=username,
                    command=command,
                    args=args,
                    message_ref=post_id or None,
                    root_id=root_id,
                    agent_name=agent_name,
                    channel_name=channel_name,
                )
            )

        if self._on_message is None:
            return None
        inbound = InboundMessage(
            channel_id=channel_id,
            channel_type=channel_type,
            sender_id=user_id,
            sender_name=username,
            content=message,
            message_ref=post_id,
            root_id=root_id,
            agent_name=agent_name,
            channel_name=channel_name,
            pending_files=_pending_files(post),
            sender_is_app=sender_is_app,
        )
        return self._on_message(inbound)  # type: ignore[return-value]

    def _handle_post_takeback(self, event_type: str, event: dict[str, Any]) -> None:
        """A post deleted or edited on Mattermost. Every bot in the channel
        receives the event, so each deletion, and each edit (told apart by its
        `edit_at`), is reported once. Mattermost moves `edit_at` only when the
        words or the files change, so a post never edited is a pin or a link
        preview, not an edit."""
        post_str = event.get("data", {}).get("post")
        try:
            post = json.loads(post_str)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Mattermost %s event without a readable post", event_type)
            return
        if post.get("type", ""):
            return
        user_id = post.get("user_id", "")
        if user_id in self._bridge_bot_ids or user_id == self._admin_user_id:
            return
        post_id = str(post.get("id") or "")
        channel_id = str(post.get("channel_id") or "")
        if not post_id or not channel_id:
            logger.warning(
                "Mattermost %s event without a post or channel id (post=%s)",
                event_type,
                post_id,
            )
            return
        loop = self._main_loop
        if loop is None:
            raise RuntimeError(f"Cannot handle {event_type} event: adapter not started")
        if event_type == "post_deleted":
            if not self._first_sighting(f"deleted:{post_id}"):
                return
            self._dispatch(self.report_message_deleted(channel_id, post_id), loop)
            return
        edit_at = post.get("edit_at") or 0
        if not edit_at or not self._first_sighting(f"edited:{post_id}:{edit_at}"):
            return
        self._dispatch(
            self.report_message_edited(channel_id, post_id, post.get("message", "")),
            loop,
        )

    def _handle_reaction(self, event: dict[str, Any], *, added: bool) -> None:
        """A reaction added to a post, or taken off one. Every bot in the
        channel receives it, so each is reported once. Mattermost names it by
        its short name (`+1`, `white_check_mark`) and does not say whether it
        is one of the server's own emoji, so a name the telemetry table does
        not know is counted as `other`. The bridge's own bots are left out."""
        data: dict[str, Any] = event.get("data", {})
        try:
            reaction = json.loads(data.get("reaction") or "")
        except (json.JSONDecodeError, TypeError):
            logger.warning("Mattermost reaction event without a readable reaction")
            return
        if not isinstance(reaction, dict):
            return
        user_id = str(reaction.get("user_id") or "")
        post_id = str(reaction.get("post_id") or "")
        emoji = str(reaction.get("emoji_name") or "")
        channel_id = str(
            reaction.get("channel_id")
            or (event.get("broadcast") or {}).get("channel_id")
            or ""
        )
        if not user_id or not post_id or not emoji or not channel_id:
            return
        if user_id in self._bridge_bot_ids or user_id == self._admin_user_id:
            return
        change = "added" if added else "removed"
        if not self._first_sighting(
            f"reaction:{change}:{post_id}:{user_id}:{emoji}:"
            f"{reaction.get('create_at')}:{reaction.get('delete_at')}"
        ):
            return
        loop = self._main_loop
        if loop is None:
            raise RuntimeError(
                f"Cannot handle reaction_{change} event: adapter not started"
            )
        self._dispatch(
            self.report_reaction(
                channel_id,
                post_id,
                sender_id=user_id,
                reaction=emoji,
                custom=False,
                added=added,
            ),
            loop,
        )

    def _handle_channel_deleted(self, event: dict[str, Any]) -> None:
        """Mattermost sends the same `channel_deleted` event when a channel is
        archived, which can be undone, and when it is deleted for good (the
        API's `permanent=true` or the CLI). Which one is told by asking for the
        channel: an archived one is still there."""
        data: dict[str, Any] = event.get("data", {})
        channel_id = str(data.get("channel_id") or "")
        if not channel_id:
            logger.warning("Mattermost channel_deleted event without a channel id")
            return
        if not self._first_sighting(
            f"channel_deleted:{channel_id}:{data.get('delete_at')}"
        ):
            return
        loop = self._main_loop
        if loop is None:
            raise RuntimeError(
                "Cannot handle channel_deleted event: adapter not started"
            )
        self._dispatch(self._report_channel_deleted(channel_id), loop)

    async def _report_channel_deleted(self, channel_id: str) -> None:
        driver = self._admin_driver
        if driver is None:
            raise RuntimeError(
                f"Cannot tell whether Mattermost channel {channel_id} was archived "
                "or deleted: adapter not started"
            )
        try:
            channel = await asyncio.to_thread(driver.channels.get_channel, channel_id)
        except ResourceNotFound:
            await self.report_channel_removed(channel_id, deleted=True)
            return
        if not channel.get("delete_at"):
            logger.info(
                "Mattermost channel %s was archived and has been restored since",
                channel_id,
            )
            return
        await self.report_channel_removed(channel_id, deleted=False)

    async def download_inbound_file(self, file: PendingFile) -> Attachment:
        """Download a post's file by its id, whatever the type: its metadata
        first, refused there when Mattermost reports it over the size limit,
        then its bytes a chunk at a time, stopping at the limit.

        The post names only the file's id, so its name and type come from the
        metadata. Both reads go through the admin driver, off the loop."""
        driver = self._admin_driver
        if driver is None:
            raise RuntimeError("Mattermost is not connected")
        loop = asyncio.get_running_loop()
        meta = await loop.run_in_executor(
            None, driver.files.get_file_metadata, file.source
        )
        filename = str(meta.get("name", file.source))
        mimetype = str(meta.get("mime_type", "")) or "application/octet-stream"
        size = meta.get("size")
        if isinstance(size, int) and size > self._max_attachment_bytes:
            raise too_large(size, self._max_attachment_bytes)
        data = await loop.run_in_executor(
            None,
            driver.client.get_file_capped,
            file.source,
            self._max_attachment_bytes,
        )
        return Attachment(filename=filename, mimetype=mimetype, data=data)

    async def _handle_user_removed(self, event: dict[str, Any]) -> None:
        """Someone left a channel, or was taken out of it.

        Mattermost sends `user_removed` twice: to the channel, naming who went
        (`data.user_id`), and to the person removed, with no `data.user_id`.
        Only the first is a member leaving the room; the second is how one of
        Switch's own bots hears it was removed, which is not a person leaving.
        It reaches every bot socket in the channel, so the same departure can
        arrive more than once, and the second is nothing to do.

        `remover_id` is whoever did it; the person themselves when they left.
        """
        data: dict[str, Any] = event.get("data", {})
        user_id = str(data.get("user_id", ""))
        broadcast: dict[str, Any] = event.get("broadcast", {})
        channel_id = str(broadcast.get("channel_id", "") or data.get("channel_id", ""))
        if not user_id or not channel_id:
            return
        if (
            user_id in self._bridge_bot_ids
            or user_id in self._bot_id_to_username
            or user_id == self._admin_user_id
            or user_id == self._admin_bot_id
        ):
            return
        loop = self._main_loop
        if loop is None or self._admin_driver is None:
            raise RuntimeError("Cannot handle user_removed: adapter not started")

        remover_id = str(data.get("remover_id", ""))
        removed_by: str | None = None
        if remover_id and remover_id != user_id:
            removed_by = await self._username_of(remover_id)
        coro = self._user_left(
            InboundUserLeave(
                channel_id=channel_id,
                external_user_id=user_id,
                removed_by_name=removed_by,
            )
        )
        self._dispatch(coro, loop)  # type: ignore[arg-type]

    async def _username_of(self, user_id: str) -> str | None:
        """A Mattermost account's username, or None if it cannot be read."""
        if self._admin_driver is None:
            return None
        try:
            user = await asyncio.get_event_loop().run_in_executor(
                None, self._admin_driver.users.get_user, user_id
            )
        except Exception:
            logger.warning("Could not resolve Mattermost user %s", user_id)
            return None
        name = user.get("username")
        return str(name) if name else None

    async def _handle_user_added(self, event: dict[str, Any]) -> None:
        data: dict[str, Any] = event.get("data", {})
        user_id = str(data.get("user_id", ""))
        if not user_id:
            return

        broadcast: dict[str, Any] = event.get("broadcast", {})
        channel_id = str(broadcast.get("channel_id", ""))
        if not channel_id:
            logger.error("user_added event missing channel_id (user=%s)", user_id)
            return

        loop = self._main_loop
        if loop is None or self._admin_driver is None:
            raise RuntimeError("Cannot handle user_added: adapter not started")

        ws_loop = asyncio.get_event_loop()
        channel = await ws_loop.run_in_executor(
            None, self._admin_driver.channels.get_channel, channel_id
        )
        channel_type = self._to_channel_type(channel.get("type", ""))
        channel_name = str(channel.get("display_name", "")) or None

        agent_name = self._bot_id_to_username.get(user_id)
        if agent_name:
            if not self._on_agent_joined:
                logger.error("No on agent joined available for bridge")
                return
            if self._unconnected_team_default(channel_id, str(channel.get("name", ""))):
                # Mattermost adds every account added to the team to these, and
                # another bot overheard it; which add this is cannot be told
                # from the event. The channel is connected by a room made for
                # it, or a `!` command run in it.
                return
            coro = self._on_agent_joined(
                InboundAgentJoin(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    agent_name=agent_name,
                    channel_name=channel_name,
                )
            )
            self._dispatch(coro, loop)  # type: ignore[arg-type]
            return

        if (
            user_id == self._admin_user_id
            or user_id == self._admin_bot_id
            or user_id in self._bridge_bot_ids
        ):
            # Switch's own accounts: the admin, and the bot it posts its
            # notices as, which it adds to a channel the first time it
            # answers there. Neither is a person joining.
            return

        if not self._on_user_joined:
            return

        try:
            user = await ws_loop.run_in_executor(
                None, self._admin_driver.users.get_user, user_id
            )
            username: str = user.get("username", user_id)
        except Exception:
            logger.exception("Failed to resolve Mattermost user %s", user_id)
            return

        coro = self._on_user_joined(
            InboundUserJoin(
                channel_id=channel_id,
                channel_type=channel_type,
                external_user_id=user_id,
                external_username=username,
                channel_name=channel_name,
            )
        )
        self._dispatch(coro, loop)  # type: ignore[arg-type]

    @classmethod
    def link_code_instructions(
        cls, code: str, connection_config: Mapping[str, object]
    ) -> str:
        # Switch hears Mattermost through its bots, its own and its agents', so
        # a channel with none of them in it is one where nothing reaches
        # Switch.
        return (
            f"Post `!link-account {code}` from that account in a Mattermost "
            "channel Switch is in. None yet? Add Switch (the switch-admin bot) "
            "or an agent to a channel first."
        )

    @classmethod
    def unlink_account_instructions(
        cls, name: str, connection_config: Mapping[str, object]
    ) -> str:
        return (
            f"post `!unlink-account {name}` in a Mattermost channel that has a "
            "Switch agent in it"
        )

    @classmethod
    def unlinkable_account_reason(cls, external_user_id: str) -> str | None:
        if external_user_id.startswith(_WEBHOOK_STAND_IN_PREFIX):
            return (
                "This stands for a Mattermost webhook, which anyone holding "
                "its URL can post through."
            )
        return None

    async def account_unlinkable_reason(self, external_user_id: str) -> str | None:
        reason = self.unlinkable_account_reason(external_user_id)
        if reason is not None:
            return reason
        driver = self._admin_driver
        if driver is None:
            raise RuntimeError(
                "The Mattermost bridge is not started, so it cannot be asked"
            )
        try:
            user = await asyncio.to_thread(driver.users.get_user, external_user_id)
        except ResourceNotFound as e:
            raise LookupError(
                f"No Mattermost account {external_user_id} exists on this server"
            ) from e
        except sync_requests.RequestException as e:
            raise RuntimeError(
                f"Could not ask Mattermost about account {external_user_id}: {e}"
            ) from e
        if user.get("is_bot"):
            return "This is a Mattermost bot's account, which whoever runs it posts as."
        return None

    async def account_id_for_session(self, token: str) -> str:
        driver = self._create_driver(token=token)
        try:
            me = await asyncio.to_thread(driver.login)
        except NoAccessTokenProvided as e:
            raise PermissionError("Mattermost did not accept that session token") from e
        except sync_requests.RequestException as e:
            raise RuntimeError(
                f"Could not ask Mattermost whose session token that is: {e}"
            ) from e
        user_id = me.get("id") if isinstance(me, dict) else None
        if not user_id:
            raise RuntimeError("Mattermost did not say whose session token that is")
        return str(user_id)

    async def search_directory_users(self, query: str) -> list[DirectoryUser]:
        """Find team members via Mattermost's own user search.

        Scoped to the bridge's team, and bots are dropped — a bot is not a
        person who can own an agent.
        """
        term = query.strip()
        if not term:
            return []

        try:
            async with asyncio.timeout(_CONNECT_WAIT_SECONDS):
                await self._connected.wait()
        except TimeoutError:
            raise RuntimeError(
                "The Mattermost bridge is not connected yet, so its directory "
                f"cannot be searched; it did not connect within {_CONNECT_WAIT_SECONDS:.0f}s."
            ) from None
        driver = self._admin_driver
        if driver is None or self._main_loop is None:
            raise RuntimeError("Mattermost adapter is not started")
        try:
            found = await self._main_loop.run_in_executor(
                None,
                driver.users.search_users,
                {"term": term, "team_id": self._team_id, "allow_inactive": False},
            )
        except Exception as e:
            raise RuntimeError(f"Mattermost user directory lookup failed: {e}") from e

        results: list[DirectoryUser] = []
        for user in found or []:
            if user.get("is_bot"):
                continue
            username = user.get("username", "") or ""
            first = user.get("first_name", "") or ""
            last = user.get("last_name", "") or ""
            full_name = " ".join(part for part in (first, last) if part)
            results.append(
                DirectoryUser(
                    external_user_id=str(user.get("id")),
                    username=username,
                    display_name=(user.get("nickname") or full_name or username),
                    email=user.get("email") or None,
                )
            )
        results.sort(key=lambda u: u.display_name.lower())
        return results

    @staticmethod
    def _to_channel_type(mm_type: str) -> ChannelType:
        if mm_type == "D":
            return "direct"
        if mm_type == "G":
            return "group"
        if mm_type == "P":
            return "channel_private"
        return "channel_public"

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _dispatch(self, coro: Any, loop: asyncio.AbstractEventLoop) -> None:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        future.add_done_callback(self._on_dispatch_done)

    @staticmethod
    def _on_dispatch_done(future: Any) -> None:
        exc = future.exception()
        if exc is not None:
            logger.error("Dispatched coroutine failed: %s", exc, exc_info=exc)

    def _create_driver(
        self,
        login_id: str | None = None,
        password: str | None = None,
        token: str | None = None,
    ) -> Driver:
        url = self._config.url.rstrip("/")
        scheme = "https" if url.startswith("https") else "http"
        host = re.sub(r"^https?://", "", url)
        port = 443 if scheme == "https" else 8065

        if ":" in host:
            host, port_str = host.rsplit(":", 1)
            port = int(port_str)

        opts: dict[str, object] = {
            "url": host,
            "scheme": scheme,
            "port": port,
            "verify": self._config.verify_tls,
            "request_timeout": _MM_REQUEST_TIMEOUT_SECONDS,
            "websocket_kw_args": {
                "create_connection": _BotSocketConnection,
                "close_timeout": _MM_SOCKET_CLOSE_TIMEOUT_SECONDS,
            },
        }
        if token:
            opts["token"] = token
        elif login_id and password:
            opts["login_id"] = login_id
            opts["password"] = password

        return Driver(opts, client_cls=NoRedirectClient)

    async def _mm_api(
        self, method: str, endpoint: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        # On a thread: the driver is blocking, and on the event loop one slow
        # Mattermost response would stall every agent and bridge in Switch.
        return await asyncio.to_thread(self._mm_api_blocking, method, endpoint, data)

    def _mm_api_blocking(
        self, method: str, endpoint: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if self._admin_driver is None:
            raise RuntimeError("Admin driver not initialized")
        try:
            resp = self._admin_driver.client.make_request(
                method, endpoint, options=data
            )
        except NoAccessTokenProvided:
            logger.warning("Mattermost session expired, re-authenticating")
            self._admin_driver.login()
            resp = self._admin_driver.client.make_request(
                method, endpoint, options=data
            )
        return resp.json()  # type: ignore[no-any-return]

    async def _find_existing_bot(
        self, username: str, *, revive: bool
    ) -> dict[str, Any] | None:
        """The bot with this username, or None. A deactivated one is enabled
        again with `revive`, and read as none without it."""
        page = 0
        per_page = 200
        while True:
            result = await self._mm_api(
                "get",
                f"/bots?include_deleted=true&page={page}&per_page={per_page}",
            )
            bots: list[dict[str, Any]] = result  # type: ignore[assignment]
            for bot in bots:
                if bot.get("username") == username:
                    if bot.get("delete_at", 0) > 0:
                        if not revive:
                            return None
                        await self._mm_api("post", f"/bots/{bot['user_id']}/enable")
                    return bot
            if len(bots) < per_page:
                return None
            page += 1


def _pending_files(post: dict[str, Any]) -> list[PendingFile]:
    """The files a post names, by the name, type and size its `metadata.files`
    gives each, so a file that is not relayed is named as its sender knows
    it. A file the metadata does not describe is named by its id, and its
    type and size come from its own metadata when it is downloaded."""
    metadata = post.get("metadata")
    described: dict[str, dict[str, Any]] = {}
    if isinstance(metadata, dict) and isinstance(metadata.get("files"), list):
        described = {
            str(info["id"]): info
            for info in metadata["files"]
            if isinstance(info, dict) and info.get("id")
        }
    pending: list[PendingFile] = []
    for file_id in post.get("file_ids", []) or []:
        info = described.get(str(file_id), {})
        name = info.get("name")
        mimetype = info.get("mime_type")
        size = info.get("size")
        pending.append(
            PendingFile(
                filename=str(name) if isinstance(name, str) and name else str(file_id),
                mimetype=str(mimetype)
                if isinstance(mimetype, str) and mimetype
                else "application/octet-stream",
                size=size
                if isinstance(size, int) and not isinstance(size, bool)
                else None,
                source=str(file_id),
            )
        )
    return pending

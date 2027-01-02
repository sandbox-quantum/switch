"""Zulip's REST API as the adapter calls it, and what its refusals mean.

Every call goes through a client held to the deployment's outbound policy.
An error answer raises `ZulipError` with Zulip's own code and words, the HTTP
status and, for a rate limit, the wait Zulip asked for. The helpers below sort
those into what a caller does next: wait and try again, tell the room, unlink
a channel, or tell an admin the bot is broken.
"""

from __future__ import annotations

import asyncio
import logging
import time
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar

import httpx

from switch_core.bridges.collaboration.zulip.config import ZulipConnectionConfig
from switch_core.outbound import (
    OutboundHostUnresolved,
    OutboundPolicy,
    guarded_async_client,
)

logger = logging.getLogger(__name__)

# Zulip holds a long poll open for about 90 seconds before it answers with a
# heartbeat, so a read must be allowed to wait longer than that.
POLL_TIMEOUT = httpx.Timeout(30.0, read=120.0)
# Redirects followed to fetch an upload: a server storing files in S3
# answers the temporary link with one, to the object.
_MAX_DOWNLOAD_REDIRECTS = 5
# What Zulip is asked to wait when it names no wait of its own.
DEFAULT_RETRY_AFTER = 5.0
# How far down a chain of causes to look: exceptions raised from one another
# a few times, never this many on purpose.
_MAX_CAUSES = 32
# Of the calls Zulip lets an account make in each window, the share a paced
# caller (`Pace`) leaves unspent, for the person whose account it is.
_LEFT_UNSPENT = 0.1
# How many times in all a paced call refused for the rate limit is made.
_PACED_TRIES = 5
# The longest a paced call waits: Zulip's window is a minute, so a longer
# wait is a limit of another kind, left to the caller's own retry.
_LONGEST_PACED_WAIT = 60.0

#: Codes that mean the bot itself can no longer act, whatever it asks.
DEAD_BOT_CODES = frozenset(
    {
        "INVALID_API_KEY",
        "USER_DEACTIVATED",
        "REALM_DEACTIVATED",
        "NONEXISTENT_SUBDOMAIN",
        "UNAUTHORIZED",
        "UNAUTHENTICATED_USER",
    }
)
#: What adding a reaction already there, or removing one that is not,
#: answers: the mark is as asked either way.
REACTION_AS_ASKED = frozenset({"REACTION_ALREADY_EXISTS", "REACTION_DOES_NOT_EXIST"})
#: What a post mentioning everyone answers in a channel, or topic, over 15
#: people, from a sender the organization does not let notify that many.
WILDCARD_MENTION_REFUSED = frozenset(
    {"STREAM_WILDCARD_MENTION_NOT_ALLOWED", "TOPIC_WILDCARD_MENTION_NOT_ALLOWED"}
)
# What Zulip answers a post to a channel the bot can no longer reach, as
# Zulip words it: an archived channel, or a private one it was taken out of.
_NOT_AUTHORIZED_TO_SEND = "Not authorized to send to channel"
# What Zulip answers a look-up of such a channel by its id.
_INVALID_CHANNEL_ID = "Invalid channel ID"
# What a post to a new topic answers in a channel that lets only some people
# start topics, none of them the bot or its owner.
_NEW_TOPIC_REFUSED = "You do not have permission to create new topics in this channel."
_ALREADY_PRUNED = "has already been pruned"
# Statuses a page in front of Zulip answers one request with, for what that
# request asked: a timeout, a large upload, a long address, a burst. Any
# other 3xx or 4xx page (a single sign-on proxy, a client certificate asked
# for, an address that is not Zulip's) is what it answers every request
# with, and the bot can do nothing until that changes.
_PER_REQUEST_STATUSES = frozenset({408, 413, 414, 429})
#: Zulip's own words for each reason it refuses the bot's credentials. It
#: answers every one of them with the code UNAUTHORIZED (its
#: `authenticated_rest_api_view` re-raises whatever the key's check raised
#: that way), so only the words tell them apart. The last two have no code
#: of their own in Zulip.
_UNAUTHORIZED_BECAUSE = (
    ("Invalid API key", "INVALID_API_KEY"),
    ("Malformed API key", "INVALID_API_KEY"),
    ("Account is deactivated", "USER_DEACTIVATED"),
    ("This organization has been deactivated", "REALM_DEACTIVATED"),
    ("Account is not associated with this subdomain", "OTHER_ORGANIZATION"),
    ("This API is not available to incoming webhook bots", "INCOMING_WEBHOOK_BOT"),
)
# Where a workspace admin gives a running connection the bot's new key.
_REPLACE_KEY = (
    "into Replace token on this connection, under Settings, Messaging apps "
    "in Switch Console or the dashboard"
)


class ZulipError(Exception):
    """An error answer from Zulip's API: its `code`, its own explanation, the
    HTTP `status`, and for a rate limit the seconds it asked to wait."""

    def __init__(
        self, code: str, msg: str, *, status: int, retry_after: float | None
    ) -> None:
        super().__init__(f"{code}: {msg}")
        self.code = code
        self.msg = msg
        self.status = status
        self.retry_after = retry_after


class AgentBotRefused(ZulipError):
    """Zulip's error answer to a call an agent's own bot made, as it gave it:
    what is wrong with an agent's bot is not wrong with the Switch bot, and
    the Switch bot may still do what it was refused."""

    @classmethod
    def of(cls, found: ZulipError) -> AgentBotRefused:
        return cls(
            found.code, found.msg, status=found.status, retry_after=found.retry_after
        )


def api_client(
    config: ZulipConnectionConfig, policy: OutboundPolicy
) -> httpx.AsyncClient:
    """The bot's API client, connecting only where the outbound policy allows."""
    return account_client(config.server_url, config.bot_email, config.api_key, policy)


def account_client(
    server_url: str, email: str, api_key: str, policy: OutboundPolicy
) -> httpx.AsyncClient:
    """An API client acting as one Zulip account: the bots' owner, or an
    agent's own bot."""
    return guarded_async_client(
        policy,
        base_url=server_url,
        auth=(email, api_key),
        timeout=httpx.Timeout(30.0),
    )


def anonymous_client(server_url: str, policy: OutboundPolicy) -> httpx.AsyncClient:
    """A client for what a Zulip server says before anyone signs in."""
    return guarded_async_client(
        policy, base_url=server_url, timeout=httpx.Timeout(30.0)
    )


def download_client(policy: OutboundPolicy) -> httpx.AsyncClient:
    """A client for an upload's temporary link: no credentials, and every hop
    of a redirect held to the outbound policy."""
    return guarded_async_client(
        policy,
        follow_redirects=True,
        max_redirects=_MAX_DOWNLOAD_REDIRECTS,
        timeout=httpx.Timeout(30.0, read=60.0),
    )


async def call(
    http: httpx.AsyncClient, method: str, path: str, **kwargs: Any
) -> dict[str, Any]:
    """One API call; Zulip's error answers raise `ZulipError` with its own words."""
    return answer(await http.request(method, path, **kwargs))


def answer(response: httpx.Response) -> dict[str, Any]:
    """What Zulip answered a call, its error answers raised as `ZulipError`
    with its own words."""
    try:
        body = response.json()
    except ValueError as exc:
        if response.status_code == 429:
            return _raise(
                "RATE_LIMIT_HIT",
                "Zulip answered 429 without JSON",
                response,
                {},
            )
        raise ZulipError(
            "NOT_JSON",
            _not_json(response.status_code),
            status=response.status_code,
            retry_after=None,
        ) from exc
    if not isinstance(body, dict):
        raise ZulipError(
            "NOT_JSON",
            f"Zulip answered {response.status_code} with JSON that is not an object",
            status=response.status_code,
            retry_after=None,
        )
    if body.get("result") != "success":
        code = str(body.get("code") or response.status_code)
        return _raise(code, str(body.get("msg", "")), response, body)
    return body


class Pace:
    """Keeps one account's calls inside Zulip's rate limit, for work that
    makes many with an account a person uses too, several at once: the agent
    bots owner making, renaming or deactivating hundreds of bots.

    Zulip answers every call with what is left of the account's allowance
    (`X-RateLimit-Remaining`, out of `X-RateLimit-Limit`) and when it is
    whole again (`X-RateLimit-Reset`, seconds since the epoch by Zulip's
    clock). A call is made only while more than a tenth of what was last
    said to be left would still be left with it and every call not yet
    answered spent; otherwise it waits for the allowance to be whole, so the
    person keeps the rest. A call refused for the limit all the same waits
    as long as Zulip asks and is made again, up to `_PACED_TRIES` times in
    all, and never longer than `_LONGEST_PACED_WAIT`: a refusal asking for
    more is raised. `account` names the account in the log."""

    #: Added to each wait: Zulip gives the moment in whole seconds, rounded
    #: down, and its clock is read from its `Date` header, also in seconds.
    margin_seconds: ClassVar[float] = 1.0

    def __init__(self, account: str) -> None:
        self._account = account
        self._resume_at = 0.0
        self._in_flight = 0
        # The allowance as last said: what was left (None until Zulip says,
        # and once it is whole), out of how many (0 until Zulip says), and
        # when, by this machine's monotonic clock, it is whole again.
        self._left: float | None = None
        self._limit = 0.0
        self._whole_at = 0.0

    async def call(
        self, http: httpx.AsyncClient, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        tries = 0
        while True:
            while (wait := self._wait()) > 0:
                await asyncio.sleep(wait)
            self._in_flight += 1
            try:
                response = await http.request(method, path, **kwargs)
            finally:
                self._in_flight -= 1
            self._note(response)
            try:
                return answer(response)
            except ZulipError as exc:
                tries += 1
                wait = exc.retry_after or DEFAULT_RETRY_AFTER
                if (
                    not throttled(exc)
                    or tries >= _PACED_TRIES
                    or wait > _LONGEST_PACED_WAIT
                ):
                    raise
                self._hold(wait)
                logger.warning(
                    "Zulip refused a call by %s for its rate limit; trying "
                    "again in %.0f s",
                    self._account,
                    wait,
                )

    def _wait(self) -> float:
        """How long the next call waits: none where it may be made now."""
        now = time.monotonic()
        if self._left is not None and now >= self._whole_at:
            self._left = None
        if self._resume_at > now:
            return self._resume_at - now
        if self._spare():
            return 0.0
        # Whole already, but the calls being answered would spend it: wait
        # for one of them.
        return max(self._whole_at - now, 0.05)

    def _spare(self) -> bool:
        """Whether one more call leaves more than `_LEFT_UNSPENT` of the
        allowance, counting the calls not yet answered as spent."""
        if not self._limit:
            return True
        left = self._limit if self._left is None else self._left
        return left - self._in_flight - 1 > self._limit * _LEFT_UNSPENT

    def _note(self, response: httpx.Response) -> None:
        headers = response.headers
        remaining = _number(headers.get("x-ratelimit-remaining"))
        limit = _number(headers.get("x-ratelimit-limit"))
        reset = _number(headers.get("x-ratelimit-reset"))
        if remaining is None or limit is None or reset is None:
            return
        spare = self._spare()
        wait = min(
            max(0.0, reset - _server_time(response)) + self.margin_seconds,
            _LONGEST_PACED_WAIT,
        )
        # Answers can come back in another order than their calls were
        # counted in: the least left and the latest whole are the truest.
        self._left = remaining if self._left is None else min(self._left, remaining)
        self._limit = limit
        self._whole_at = max(self._whole_at, time.monotonic() + wait)
        if spare and not self._spare():
            logger.info(
                "Zulip's rate limit leaves %s %d of %d calls, so its next "
                "calls wait %.0f s",
                self._account,
                remaining,
                limit,
                wait,
            )

    def _hold(self, seconds: float) -> None:
        """Hold the next call for `seconds` from now, unless it already is."""
        self._resume_at = max(self._resume_at, time.monotonic() + seconds)


def _server_time(response: httpx.Response) -> float:
    """The time by Zulip's clock as it answered, from its `Date` header, or
    by this machine's where it sent none Switch can read."""
    stamp = response.headers.get("date")
    if stamp:
        try:
            return parsedate_to_datetime(stamp).timestamp()
        except (TypeError, ValueError):
            pass
    return time.time()


def _not_json(status: int) -> str:
    if status == 413:
        return "too large for the server (HTTP 413)"
    return f"Zulip answered {status} without JSON"


def _raise(
    code: str, msg: str, response: httpx.Response, body: dict[str, Any]
) -> dict[str, Any]:
    retry_after: float | None = None
    if code == "RATE_LIMIT_HIT" or response.status_code == 429:
        code = "RATE_LIMIT_HIT"
        retry_after = _seconds(body.get("retry-after"))
        if retry_after is None:
            retry_after = _seconds(response.headers.get("retry-after"))
        if retry_after is None:
            retry_after = DEFAULT_RETRY_AFTER
    raise ZulipError(code, msg, status=response.status_code, retry_after=retry_after)


def _seconds(value: object) -> float | None:
    seconds = _number(value)
    return None if seconds is None else max(0.0, seconds)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value))
    except ValueError:
        return None


def zulip_error_in(exc: BaseException) -> ZulipError | None:
    """The `ZulipError` in `exc`'s chain of causes, outermost first. Each
    link is looked at once, so an exception raised from itself ends it."""
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen and len(seen) < _MAX_CAUSES:
        if isinstance(link, ZulipError):
            return link
        seen.add(id(link))
        link = link.__cause__
    return None


def throttled(exc: BaseException) -> bool:
    return isinstance(exc, ZulipError) and exc.code == "RATE_LIMIT_HIT"


def transient(exc: BaseException) -> bool:
    """Whether a failure may not happen again, so the work is worth repeating:
    the server out of reach (its name too, for a moment) or failing on its
    side, a timeout, or a rate limit."""
    if isinstance(exc, httpx.HTTPError | OutboundHostUnresolved):
        return True
    if not isinstance(exc, ZulipError):
        return False
    return (
        exc.code in ("RATE_LIMIT_HIT", "REQUEST_TIMEOUT", "SERVER_NOT_READY")
        or exc.status == 408
        or exc.status >= 500
    )


def channel_gone(exc: BaseException) -> bool:
    """Whether Zulip refused because the channel is out of the bot's reach:
    gone, archived, or private and the bot taken out of it. Zulip answers
    some of these the same way it answers a channel whose posting rules
    leave the bot out, so a caller asks again before acting on it."""
    found = zulip_error_in(exc)
    return found is not None and (
        found.code == "STREAM_DOES_NOT_EXIST"
        or _NOT_AUTHORIZED_TO_SEND in found.msg
        or (found.code == "BAD_REQUEST" and found.msg == _INVALID_CHANNEL_ID)
    )


def new_topic_refused(exc: BaseException) -> bool:
    """Whether Zulip refused a post because the channel lets only some
    people start a topic, and the topic it went to has no messages yet."""
    found = zulip_error_in(exc)
    return found is not None and found.msg == _NEW_TOPIC_REFUSED


def queue_lost(exc: BaseException) -> bool:
    """Whether the event queue can't be read from where Switch is: Zulip
    dropped it, or already let go of events past the position asked for
    (another copy of the bridge acknowledged them). Either way the queue is
    made again and what it missed caught up on."""
    found = zulip_error_in(exc)
    return found is not None and (
        found.code == "BAD_EVENT_QUEUE_ID"
        or (found.code == "BAD_REQUEST" and _ALREADY_PRUNED in found.msg)
    )


def _proxy_page(found: ZulipError) -> bool:
    return (
        found.code == "NOT_JSON"
        and 300 <= found.status < 500
        and found.status not in _PER_REQUEST_STATUSES
    )


def refusal_code(found: ZulipError) -> str:
    """Zulip's code for why it refused, an UNAUTHORIZED answer read by its
    words (`_UNAUTHORIZED_BECAUSE`). One in words not listed there stays
    UNAUTHORIZED."""
    if found.code == "UNAUTHORIZED":
        for words, code in _UNAUTHORIZED_BECAUSE:
            if words in found.msg:
                return code
    return found.code


def dead_bot(exc: BaseException) -> bool:
    """Whether `exc` says the bot itself can no longer act."""
    found = zulip_error_in(exc)
    return found is not None and (found.code in DEAD_BOT_CODES or _proxy_page(found))


def dead_bot_attention(exc: BaseException, server_url: str) -> str | None:
    """What a workspace admin has to do when the bot can no longer act, or
    None when `exc` says nothing of the kind: never None where `dead_bot`
    is True."""
    found = zulip_error_in(exc)
    if found is None:
        return None
    code = refusal_code(found)
    if code == "INVALID_API_KEY":
        return (
            "Zulip no longer accepts the bot's API key: it was regenerated, or "
            "the bot was reactivated under a new owner, which gives it a new "
            "key. Paste the new key (what follows key= in the bot's zuliprc) "
            f"{_REPLACE_KEY}."
        )
    if code == "USER_DEACTIVATED":
        return (
            "The Zulip bot is deactivated, so Switch can neither hear nor post. "
            "Zulip deactivates a bot when its owner is deactivated. A Zulip "
            "admin can reactivate it under Organization settings, Bots, which "
            "makes them its owner and gives it a new key. Paste that key (what "
            f"follows key= in the bot's zuliprc) {_REPLACE_KEY}."
        )
    server = server_attention(found, server_url)
    if server is not None:
        return server
    if found.code in DEAD_BOT_CODES:
        return (
            f"Zulip at {server_url} refused the bot's credentials: {found.msg}. "
            "If the bot has a new key, paste it (what follows key= in the bot's "
            f"zuliprc) {_REPLACE_KEY}."
        )
    return None


def server_attention(exc: BaseException, server_url: str) -> str | None:
    """What a refusal says is wrong with the Zulip organization, or with the
    address Switch reaches it at, or None for neither; worded for a
    connection being set up and a running one alike."""
    found = zulip_error_in(exc)
    if found is None:
        return None
    code = refusal_code(found)
    if code == "REALM_DEACTIVATED":
        return (
            f"The Zulip organization at {server_url} is deactivated, so Switch "
            "can't reach it. Reactivate it in Zulip, or remove this connection."
        )
    if code == "NONEXISTENT_SUBDOMAIN":
        return (
            f"Zulip says there is no organization at {server_url}. Check the "
            "address: it's the site in the bot's zuliprc."
        )
    if code == "OTHER_ORGANIZATION":
        return (
            "The bot belongs to another Zulip organization than the one at "
            f"{server_url}. Check the address: it's the site in the bot's zuliprc."
        )
    if _proxy_page(found):
        return (
            f"Zulip at {server_url} answered with a web page instead of its API "
            f"(HTTP {found.status}), as a single sign-on proxy or a wrong address "
            "does. Make sure Switch can reach the Zulip API at that address "
            "directly."
        )
    return None

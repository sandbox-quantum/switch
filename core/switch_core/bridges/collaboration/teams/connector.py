from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from switch_core.bridges.collaboration.inbound_files import read_capped
from switch_core.bridges.collaboration.teams.identity import (
    BOT_CONNECTOR_HOSTS,
    TeamsTokens,
)

logger = logging.getLogger(__name__)

ACTIVITY_SIZE_LIMIT = 64 * 1024
"""Refuse an activity that measures more than this against Teams' own metric.

Microsoft asks that a bot message stay within 80 KB and describes its own
ceiling of 100 KB as approximate, counted in UTF-16. Two readings of "80 KB"
are possible — bytes, or code units — so this sits below the smaller of them
with room to spare, and the measurement covers the whole activity: the card,
the mention entities, the body text repeated in `fallbackText` and the preview
in `summary`. Going over earns a 413 the sender cannot do anything useful
with; refusing here names the size instead, and `activity_size` lets a sender
split a long message to fit before it gets that far.

This is the platform's metric and not the bytes actually sent, which are
UTF-8. Neither encoding is reliably the larger — ASCII doubles in UTF-16 while
CJK grows in UTF-8 instead — so the budget is set far enough under the
platform's ceiling to cover the gap either way rather than guessing which text
is coming. A refusal reports both numbers so the reader can tell which one was
measured.
"""


class BotConnectorError(RuntimeError):
    """A Bot Connector call did not do what was asked.

    The subclass is the part that matters. What a caller may conclude about
    the platform's state differs completely between "it said no" and "it never
    answered", and a single flattened error makes those indistinguishable —
    which is how a publication that may well have happened gets retried, or a
    reservation that nothing was written for gets discarded.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None,
        retry_after: float | None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        # The `error.code` of Teams' JSON answer, such as
        # `BotNotInConversationRoster`. Only an answer Teams gave in that shape
        # has one; a refusal made here, or a call Teams never answered, has
        # none.
        self.code = code


class BotConnectorRefused(BotConnectorError):
    """Teams answered and declined. Nothing was written."""


class ActivityTooLarge(BotConnectorRefused):
    """The activity is over the size Teams takes: refused here before it was
    sent, or answered 413 by Teams. Nothing was written, and a smaller one may
    be."""


class BotConnectorNotInConversation(BotConnectorRefused):
    """The app is not a member of the conversation addressed, which is what
    Teams answers for a private channel nobody has added the app to. Posting
    again is refused again until someone adds it."""


class BotConnectorGone(BotConnectorRefused):
    """The conversation or activity addressed does not exist."""


class BotConnectorThrottled(BotConnectorRefused):
    """Rate limited. `retry_after` is Teams' own answer where it gave one."""


class BotConnectorConflict(BotConnectorRefused):
    """The activity changed under the edit, which therefore did not apply."""


class BotConnectorUnavailable(BotConnectorError):
    """Teams did not answer, or answered that it could not say.

    The outcome is unknown: the message may exist. A caller holding a
    reservation for it must keep it rather than treat this as a refusal.
    """


class BotConnectorUnaddressable(BotConnectorError):
    """Teams accepted the activity but returned no id for it.

    The message is presumed to exist and cannot be edited or deleted, so this
    is not a refusal either — the same uncertain outcome reached by a different
    route.
    """


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning(
            "Teams sent a Retry-After this cannot read (%r); backing off on our "
            "own schedule instead",
            raw,
        )
        return None


def _error_code(resp: httpx.Response) -> str | None:
    """The `error.code` of a Bot Connector error answer, or None when the body
    is not in that shape."""
    try:
        data = resp.json()
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and code else None


def _failure(operation: str, resp: httpx.Response) -> BotConnectorError:
    status = resp.status_code
    code = _error_code(resp)
    detail = f"{operation} failed ({status}): {resp.text}"
    if status == 429:
        return BotConnectorThrottled(
            detail, status=status, retry_after=_retry_after(resp), code=code
        )
    if status == 412:
        return BotConnectorConflict(detail, status=status, retry_after=None, code=code)
    if status == 404:
        return BotConnectorGone(detail, status=status, retry_after=None, code=code)
    if status == 413:
        return ActivityTooLarge(detail, status=status, retry_after=None, code=code)
    if status == 403 and code == "BotNotInConversationRoster":
        return BotConnectorNotInConversation(
            detail, status=status, retry_after=None, code=code
        )
    if status == 408:
        # A timeout reported as a status is still a timeout: Teams may have
        # done the work and given up on saying so.
        return BotConnectorUnavailable(
            detail, status=status, retry_after=None, code=code
        )
    if 400 <= status < 500:
        return BotConnectorRefused(detail, status=status, retry_after=None, code=code)
    return BotConnectorUnavailable(detail, status=status, retry_after=None, code=code)


def _utf16_size(text: str) -> int:
    return len(text.encode("utf-16-le"))


def activity_size(body: dict[str, Any]) -> int:
    """What `body` measures against `ACTIVITY_SIZE_LIMIT`, without refusing
    it: so a sender can fit a message to the limit before posting it."""
    return _utf16_size(json.dumps(body, ensure_ascii=False))


def is_bot_connector_url(url: str) -> bool:
    """Whether `url` is on Microsoft's Bot Connector, where an image a person
    pasted into a chat is read from with the bot's token."""
    if "\\" in url or any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and (parts.hostname or "") in BOT_CONNECTOR_HOSTS
        and port in (None, 443)
        and not parts.username
        and not parts.password
    )


def checked_payload(operation: str, body: dict[str, Any]) -> bytes:
    """`body` as sent, or `ActivityTooLarge` when it is over the size limit."""
    text = json.dumps(body, ensure_ascii=False)
    wire = text.encode()
    measured = _utf16_size(text)
    if measured > ACTIVITY_SIZE_LIMIT:
        raise ActivityTooLarge(
            f"{operation} was not attempted: the activity measures {measured} "
            f"bytes against Teams' UTF-16 metric, over the {ACTIVITY_SIZE_LIMIT} "
            f"allowed here. It is {len(wire)} bytes of UTF-8 on the wire.",
            status=None,
            retry_after=None,
        )
    return wire


class BotConnectorClient:
    """Thin async client over the Bot Framework Connector REST API.

    The connector is reached at the per-tenant ``serviceUrl`` carried on inbound
    activities (regional, e.g. ``https://smba.trafficmanager.net/amer/``). Every
    call is authorised with an app-only Bot Connector token from the shared
    token provider.

    `allowed_hosts` bounds where that token may go. Under the distributed app
    the token posts into every approving organisation's Teams, and a service
    URL is learned from traffic and kept in config, so an address that is not
    Microsoft's is refused here, on every call, before the token is attached.
    None leaves a bring-your-own bridge's own token, which reaches only its
    own organisation, unrestricted.

    `on_bot_disabled` is told when Teams answers that an admin has blocked the
    app, which no individual call can do anything about and which somebody has
    to be told.

    Every failure leaves here as a `BotConnectorError` saying which kind it was,
    including a transport failure: an `httpx` exception escaping raw would reach
    callers that have no way to tell it from a refusal.
    """

    def __init__(
        self,
        *,
        tokens: TeamsTokens,
        http: httpx.AsyncClient,
        allowed_hosts: frozenset[str] | None,
        on_bot_disabled: Callable[[], None],
    ) -> None:
        self._tokens = tokens
        self._http = http
        self._allowed_hosts = allowed_hosts
        self._on_bot_disabled = on_bot_disabled

    def _refuse_foreign_host(self, operation: str, url: str) -> None:
        if self._allowed_hosts is None:
            return
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname in self._allowed_hosts:
            return
        raise BotConnectorRefused(
            f"{operation} was not attempted: {parts.hostname!r} is not a Bot "
            "Connector host, and this app's token is only ever sent to "
            "Microsoft.",
            status=None,
            retry_after=None,
        )

    async def _headers(self) -> dict[str, str]:
        token = await self._tokens.bot_token()
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _base(service_url: str) -> str:
        return service_url if service_url.endswith("/") else service_url + "/"

    async def _call(
        self,
        *,
        operation: str,
        method: str,
        url: str,
        body: dict[str, Any] | None,
    ) -> httpx.Response:
        self._refuse_foreign_host(operation, url)
        headers = await self._headers()
        content: bytes | None = None
        if body is not None:
            # Serialised once, so the bytes the guard measured are the bytes
            # that go out.
            content = checked_payload(operation, body)
            headers["Content-Type"] = "application/json"
        try:
            resp = await self._http.request(
                method, url, content=content, headers=headers
            )
        except httpx.HTTPError as error:
            raise BotConnectorUnavailable(
                f"{operation} did not complete: {error}",
                status=None,
                retry_after=None,
            ) from error
        if resp.status_code >= 300:
            failure = _failure(operation, resp)
            if failure.status == 403 and failure.code == "BotDisabledByAdmin":
                self._on_bot_disabled()
            raise failure
        return resp

    @staticmethod
    def _identifier(operation: str, resp: httpx.Response, field: str) -> str:
        try:
            data = resp.json()
        except ValueError as error:
            raise BotConnectorUnaddressable(
                f"{operation} was accepted ({resp.status_code}) but the response "
                f"was not JSON, so the message it wrote cannot be addressed again.",
                status=resp.status_code,
                retry_after=None,
            ) from error
        value = data.get(field) if isinstance(data, dict) else None
        # A string, and not merely something truthy: this becomes the address
        # the message is edited and deleted at, and `str()` of a number, a
        # `True` or a nested object would turn a malformed answer into an
        # address this claims to have confirmed.
        if not isinstance(value, str) or not value.strip():
            raise BotConnectorUnaddressable(
                f"{operation} was accepted ({resp.status_code}) but returned no "
                f"usable {field} ({value!r}), so the message it wrote cannot be "
                "edited or deleted.",
                status=resp.status_code,
                retry_after=None,
            )
        return value

    async def create_channel_thread(
        self,
        *,
        service_url: str,
        channel_id: str,
        tenant_id: str,
        activity: dict[str, Any],
    ) -> tuple[str, str]:
        """Start a new thread in a Teams channel with ``activity``.

        Names the organisation the channel belongs to, as Microsoft asks of a
        proactive message: with one app serving many organisations, the
        channel id alone is not what decides where the thread is opened.

        Returns ``(conversation_id, activity_id)`` — the new thread's
        conversation id and the posted message's id (its thread root).
        """
        operation = f"Starting a thread in Teams channel {channel_id}"
        resp = await self._call(
            operation=operation,
            method="POST",
            url=f"{self._base(service_url)}v3/conversations",
            body={
                "isGroup": True,
                "channelData": {
                    "channel": {"id": channel_id},
                    "tenant": {"id": tenant_id},
                },
                "activity": activity,
            },
        )
        return (
            self._identifier(operation, resp, "id"),
            self._identifier(operation, resp, "activityId"),
        )

    async def get_conversation_member(
        self, *, service_url: str, conversation_id: str, member_id: str
    ) -> dict[str, Any]:
        """One member of a conversation the bot is in, as Teams knows them to
        this bot (a `ChannelAccount`).

        `conversation_id` may be a team's own id (its General channel's), and
        `member_id` the person's Entra object id: the answer's `id` is then the
        `29:` id this bot reaches them by. Teams refuses (`BotConnectorRefused`)
        when the bot is not in the conversation or the person is not.
        """
        operation = f"Looking up {member_id} in Teams conversation {conversation_id}"
        resp = await self._call(
            operation=operation,
            method="GET",
            url=(
                f"{self._base(service_url)}v3/conversations/"
                f"{quote(conversation_id, safe=':@')}/members/"
                f"{quote(member_id, safe=':')}"
            ),
            body=None,
        )
        member = self._json_object(operation, resp)
        self._string_field(operation, resp, member, "id")
        return member

    async def create_personal_conversation(
        self, *, service_url: str, bot_id: str, member_id: str, tenant_id: str
    ) -> str:
        """Open the one-to-one chat between the bot and one person; return its
        conversation id (`a:…`).

        Teams keeps one such chat per bot and person, so asking again answers
        the same chat. Names the organisation twice, as Microsoft's proactive
        messaging asks: `tenantId`, and `channelData.tenant` for the Teams
        channel's own reading of it.
        """
        operation = f"Opening a Teams chat with {member_id}"
        resp = await self._call(
            operation=operation,
            method="POST",
            url=f"{self._base(service_url)}v3/conversations",
            body={
                "isGroup": False,
                "bot": {"id": bot_id},
                "members": [{"id": member_id}],
                "tenantId": tenant_id,
                "channelData": {"tenant": {"id": tenant_id}},
            },
        )
        return self._string_field(
            operation, resp, self._json_object(operation, resp), "id"
        )

    @staticmethod
    def _json_object(operation: str, resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError as error:
            raise BotConnectorUnaddressable(
                f"{operation} was accepted ({resp.status_code}) but the response "
                "was not JSON.",
                status=resp.status_code,
                retry_after=None,
            ) from error
        if not isinstance(data, dict):
            raise BotConnectorUnaddressable(
                f"{operation} was accepted ({resp.status_code}) but the response "
                f"was not an object ({data!r}).",
                status=resp.status_code,
                retry_after=None,
            )
        return data

    @staticmethod
    def _string_field(
        operation: str, resp: httpx.Response, data: dict[str, Any], field: str
    ) -> str:
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise BotConnectorUnaddressable(
                f"{operation} was accepted ({resp.status_code}) but returned no "
                f"usable {field} ({value!r}).",
                status=resp.status_code,
                retry_after=None,
            )
        return value

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        """Post ``activity`` to an existing conversation; return its message id."""
        operation = f"Sending to Teams conversation {conversation_id}"
        resp = await self._call(
            operation=operation,
            method="POST",
            url=(
                f"{self._base(service_url)}v3/conversations/"
                f"{conversation_id}/activities"
            ),
            body=activity,
        )
        return self._identifier(operation, resp, "id")

    async def send_targeted(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        """Post ``activity`` as a targeted message, seen only by its
        ``recipient``, and return its message id.

        Teams' targeted messages: the same call as any send, flagged with
        ``isTargetedActivity=true``
        (https://learn.microsoft.com/en-us/microsoftteams/platform/agents-in-teams/targeted-messages).
        """
        operation = (
            f"Sending a targeted message to Teams conversation {conversation_id}"
        )
        resp = await self._call(
            operation=operation,
            method="POST",
            url=(
                f"{self._base(service_url)}v3/conversations/"
                f"{conversation_id}/activities?isTargetedActivity=true"
            ),
            body=activity,
        )
        return self._identifier(operation, resp, "id")

    async def send_signal(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> None:
        """Post an activity nothing will ever address again, such as typing.

        Separate from `send_to_conversation` because that one treats a missing
        id as a fault, and an ephemeral activity is not required to have one.
        """
        await self._call(
            operation=f"Signalling Teams conversation {conversation_id}",
            method="POST",
            url=(
                f"{self._base(service_url)}v3/conversations/"
                f"{conversation_id}/activities"
            ),
            body=activity,
        )

    async def update_activity(
        self,
        *,
        service_url: str,
        conversation_id: str,
        activity_id: str,
        activity: dict[str, Any],
    ) -> None:
        await self._call(
            operation=f"Updating Teams activity {activity_id}",
            method="PUT",
            url=(
                f"{self._base(service_url)}v3/conversations/"
                f"{conversation_id}/activities/{activity_id}"
            ),
            body=activity,
        )

    async def delete_activity(
        self, *, service_url: str, conversation_id: str, activity_id: str
    ) -> None:
        await self._call(
            operation=f"Deleting Teams activity {activity_id}",
            method="DELETE",
            url=(
                f"{self._base(service_url)}v3/conversations/"
                f"{conversation_id}/activities/{activity_id}"
            ),
            body=None,
        )

    async def read_attachment(
        self, url: str, *, limit: int
    ) -> tuple[bytes, str | None]:
        """The bytes of an image a person pasted into a Teams chat, read from
        the address its activity gave, and the content type Teams gave them,
        reading no more than `limit` of it (`FileTooLarge` past that, as soon
        as it is passed).

        Only Microsoft's Bot Connector is sent the token (`BOT_CONNECTOR_HOSTS`),
        whichever app this bridge serves: unlike a service URL, the address is
        read out of a message, and a bring-your-own bridge's token is no more
        anybody else's to have."""
        operation = "Reading an image from Teams"
        if not is_bot_connector_url(url):
            raise BotConnectorRefused(
                f"{operation} was not attempted: {url!r} is not on a Bot "
                "Connector host, and this app's token is only ever sent to "
                "Microsoft.",
                status=None,
                retry_after=None,
            )
        headers = await self._headers()
        try:
            async with self._http.stream("GET", url, headers=headers) as resp:
                if resp.status_code >= 300:
                    await resp.aread()
                    raise _failure(operation, resp)
                data = await read_capped(resp.aiter_bytes(), limit)
                return data, resp.headers.get("content-type")
        except httpx.HTTPError as error:
            raise BotConnectorUnavailable(
                f"{operation} did not complete: {error}",
                status=None,
                retry_after=None,
            ) from error

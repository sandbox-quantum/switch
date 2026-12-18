"""The client for signal-cli's HTTP daemon (`signal-cli daemon --http`).

Two endpoints matter: JSON-RPC calls on `/api/v1/rpc`, and a Server-Sent
Events stream on `/api/v1/events` carrying what an account receives. A
daemon in multi-account mode holds many accounts, and both endpoints name
the one they are for.

Two ways in, never mixed:

- `SignalDaemon.for_server` is the server's own daemon, the official app's.
  Its token comes from server config and goes nowhere else: a plain client
  that reads no proxy settings from the environment and follows no
  redirects.
- `SignalDaemon.for_workspace` is a daemon a workspace runs itself, reached
  through the guarded client, so its address answers to the deployment's
  outbound policy. The server daemon's address is refused here, whatever the
  policy allows.

Event streams have a client of their own, with no cap on its connections:
each bridge held keeps one stream open for good, and on a shared client
enough of them would leave no connection for a send.

Nothing a daemon answers is taken whole on trust, since a workspace's own
daemon can answer anything: answers must come unencoded (no gzip to inflate),
and each is read only as far as its call can answer (`answer_limit_of`; an
event, `EVENT_LIMIT`). An answer refused for either came after signal-cli
carried the call out, so it is `SignalAnswerUnreadable`: a send may have
gone out.

What a bridge may do with an account goes through `for_account`, which is
limited to messaging: linking, deleting or re-registering an account is the
installer's, on the daemon itself.
"""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import json
import logging
import re
import socket
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from switch_core.bridges.collaboration.inbound_files import FileTooLarge, read_capped
from switch_core.outbound import OutboundPolicy, guarded_async_client

logger = logging.getLogger(__name__)

#: JSON-RPC error codes signal-cli answers with.
USER_ERROR = -1
IO_ERROR = -3
UNTRUSTED_KEY = -4
RATE_LIMIT = -5
CAPTCHA_REJECTED = -6
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

#: The methods a bridge may call on its own account. Anything that links,
#: unlinks, registers or changes the account itself is left out.
MESSAGING_METHODS = frozenset(
    {
        "send",
        "sendReaction",
        "sendReceipt",
        "sendTyping",
        "remoteDelete",
        "sendPollCreate",
        "sendPollTerminate",
        "getAttachment",
        "listGroups",
        "updateGroup",
        "quitGroup",
        "listContacts",
        "getUserStatus",
        "listDevices",
    }
)

#: What `updateGroup` may carry from a bridge: the group, which accepts its
#: pending invite. Renaming, adding or removing members is not a bridge's.
_ACCEPT_INVITE_PARAMS = frozenset({"groupId", "group-id"})

_RPC_TIMEOUT = 30.0
#: How long connecting to a daemon may take. One that can't take a
#: connection in this long is down or out of reach, and waiting longer
#: would outlast whoever asked: the dashboard and Console wait 30 s for the
#: daemon check.
CONNECT_TIMEOUT = 10.0
_START_LINK_TIMEOUT = 30.0
#: How long `finishLink` waits for the phone before signal-cli gives up on
#: the link it started.
FINISH_LINK_TIMEOUT = 120.0

#: How long an event stream may send nothing before it is taken for dead.
#: signal-cli sends a keepalive comment every `--sse-keepalive-interval`
#: seconds (15 by default, 5 in Switch's image), so a stream silent for
#: longer than this is a connection that died without closing: a proxy, NAT
#: or load balancer that dropped it.
STREAM_READ_TIMEOUT = 45.0

#: The most an answer to a call is read to. An answer is parsed whole once
#: read, which takes many times its size in memory, so each call is read
#: only as far as signal-cli can answer it: little for its version and the
#: link calls; one result per recipient for anything that sends, a group
#: having at most 1000 members; a list of the accounts it has; and its
#: contacts and groups, which grow with the account: a contact is a few
#: hundred bytes with its profile, and everyone the account ever wrote to is
#: one, and a full group is some tens of KiB. A file (`getAttachment`) is
#: sized by its caller to the file cap.
SMALL_ANSWER_LIMIT = 64 * 1024
SEND_ANSWER_LIMIT = 1024 * 1024
LIST_ANSWER_LIMIT = 2 * 1024 * 1024
CONTACTS_AND_GROUPS_ANSWER_LIMIT = 16 * 1024 * 1024
_ANSWER_LIMITS: Mapping[str, int] = {
    "version": SMALL_ANSWER_LIMIT,
    "startLink": SMALL_ANSWER_LIMIT,
    "finishLink": SMALL_ANSWER_LIMIT,
    "deleteLocalAccountData": SMALL_ANSWER_LIMIT,
    "removeContact": SMALL_ANSWER_LIMIT,
    "listDevices": SMALL_ANSWER_LIMIT,
    "getUserStatus": SMALL_ANSWER_LIMIT,
    "send": SEND_ANSWER_LIMIT,
    "sendReaction": SEND_ANSWER_LIMIT,
    "sendReceipt": SEND_ANSWER_LIMIT,
    "sendTyping": SEND_ANSWER_LIMIT,
    "remoteDelete": SEND_ANSWER_LIMIT,
    "sendPollCreate": SEND_ANSWER_LIMIT,
    "sendPollTerminate": SEND_ANSWER_LIMIT,
    "updateGroup": SEND_ANSWER_LIMIT,
    "quitGroup": SEND_ANSWER_LIMIT,
    "listAccounts": LIST_ANSWER_LIMIT,
    "listGroups": CONTACTS_AND_GROUPS_ANSWER_LIMIT,
    "listContacts": CONTACTS_AND_GROUPS_ANSWER_LIMIT,
}
#: The most one line, and one event, of an event stream may be. An event is
#: a message's envelope, never its files.
EVENT_LIMIT = 4 * 1024 * 1024

#: The slowest upload a send carrying files is given time for, in bytes of
#: its request a second. signal-cli answers a send only once it has uploaded
#: every file to Signal, and goes on sending one whose caller gave up, so a
#: send timed out too soon would go out twice when it is sent again.
_SLOWEST_UPLOAD_BYTES_PER_SECOND = 128 * 1024

#: The origins of the server's own daemons, as `for_server` registered them.
_server_daemons: dict[str, tuple[str, int]] = {}

_BARE_UUID = re.compile(r"^[0-9a-f]{32}$")
_PHONE_NUMBER = re.compile(r"\+?\d[\d\s().-]{5,}\d")


def redact_numbers(text: str) -> str:
    """`text` with anything that looks like a phone number taken out."""
    return _PHONE_NUMBER.sub("[number]", text)


def normalize_aci(value: str) -> str | None:
    """An ACI in its one spelling (lowercase, dashed), whether it came with
    dashes or without; None for anything that is not one."""
    bare = value.strip().lower().replace("-", "")
    if not _BARE_UUID.fullmatch(bare):
        return None
    return f"{bare[:8]}-{bare[8:12]}-{bare[12:16]}-{bare[16:20]}-{bare[20:]}"


class SignalDaemonError(Exception):
    """signal-cli answered a call with a JSON-RPC error, or the daemon's
    address answered with an HTTP status in place of one."""

    def __init__(self, code: int, message: str, data: object | None) -> None:
        super().__init__(f"{message} (code {code})")
        self.code = code
        self.message = message
        self.data = data


class SignalDaemonUnauthorized(SignalDaemonError):
    """The token proxy in front of the daemon refused the secret (401)."""


class SignalHostRefused(SignalDaemonError):
    """signal-cli refused the request's Host header (421): it answers only
    requests addressed to localhost unless it listens on every address."""


class SignalDaemonUnavailable(SignalDaemonError):
    """The proxy in front of signal-cli answered for it with 502 or 503:
    signal-cli is down or still starting, so nothing was sent."""


class SignalAnswerLost(SignalDaemonError):
    """The proxy in front of signal-cli gave up waiting for it (504).
    signal-cli carries on with a call its caller gave up on, so a send may
    still have gone out."""


class SignalAnswerUnreadable(SignalDaemonError):
    """signal-cli answered a call, so carried it out, but the answer is not
    one Switch reads: compressed, over the size it is read to, or not a
    JSON-RPC answer. A send may have gone out."""


class SignalAnswerTooLarge(SignalAnswerUnreadable):
    """The daemon's answer to a call was over the size it is read to; the
    rest of it was not read."""


class SignalStreamSilent(httpx.ReadTimeout):
    """An event stream was answered, then sent nothing, keepalives
    included, for `STREAM_READ_TIMEOUT`: as one a proxy in front of the
    daemon buffers. A stream whose answer never came is a plain
    `httpx.ReadTimeout`."""


@dataclass(frozen=True)
class SignalEvent:
    """One event off an account's stream."""

    #: The SSE `id:`, which resumes the stream after it (`Last-Event-ID`).
    id: str | None
    #: The account it was received by: its number, or its ACI when it has none.
    account: str
    envelope: Mapping[str, object] | None
    exception: Mapping[str, object] | None


@dataclass(frozen=True)
class SignalAccount:
    #: None for an account made without a phone number.
    number: str | None
    aci: str


@dataclass(frozen=True)
class AccountListing:
    """What `listAccounts` answered: the accounts it named by ACI, and how
    many entries it gave that named none, which a caller deciding what is
    missing from the daemon cannot account for."""

    accounts: list[SignalAccount]
    unreadable: int


def answer_limit_of(method: str) -> int:
    """The most `method`'s answer is read to (`_ANSWER_LIMITS`). Raises
    `ValueError` for a call whose answer its caller sizes (`getAttachment`)
    or that has no size here."""
    limit = _ANSWER_LIMITS.get(method)
    if limit is None:
        raise ValueError(f"No answer size for signal-cli's {method}; pass one")
    return limit


def daemon_origin(url: str) -> str:
    """`url` as scheme, host and port, so two spellings of one address
    compare equal. Raises `ValueError` for an address with no host."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or scheme not in ("http", "https"):
        raise ValueError(f"{url!r} is not an http(s) address")
    port = parts.port or (443 if scheme == "https" else 80)
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}:{port}"


def is_server_daemon(url: str) -> bool:
    """Whether `url` is the address of the server's own daemon."""
    return daemon_origin(url) in _server_daemons


async def server_daemon_addresses() -> set[tuple[str, int]]:
    """Every (address, port) the server's own daemons resolve to, for
    refusing a workspace's daemon that is the server's under another name.
    One that does not resolve right now counts by its name alone."""
    found: set[tuple[str, int]] = set()
    for host, port in _server_daemons.values():
        try:
            literal = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            literal = None
        if literal is not None:
            found.add((str(literal), port))
            continue
        try:
            addresses = await _resolve_any(host, port)
        except OSError as exc:
            logger.warning(
                "Could not resolve the server's Signal daemon %s to compare a "
                "workspace's daemon against it: %s",
                host,
                exc,
            )
            continue
        found.update((address, port) for address in addresses)
    return found


async def _resolve_any(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return [str(info[4][0]).split("%", 1)[0] for info in infos]


class SignalDaemon:
    """One signal-cli daemon, reached at `url`."""

    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        streams: httpx.AsyncClient,
        url: str,
        secret: str | None,
    ) -> None:
        self._http = http
        self._streams = streams
        self._url = url.rstrip("/")
        self._headers = {"Accept-Encoding": "identity"}
        if secret:
            self._headers["Authorization"] = f"Bearer {secret}"
        self._ids = itertools.count(1)
        self.origin = daemon_origin(url)

    @classmethod
    def for_server(cls, url: str, secret: str) -> SignalDaemon:
        """The server's own daemon, with its token. Registers its address so
        no workspace's daemon may be it (`is_server_daemon`)."""
        if not secret:
            raise ValueError("The server's Signal daemon needs its token")
        origin = daemon_origin(url)
        parts = urlsplit(url)
        _server_daemons[origin] = (
            (parts.hostname or "").lower(),
            parts.port or (443 if parts.scheme == "https" else 80),
        )
        http = httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=_RPC_TIMEOUT
        )
        streams = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=_RPC_TIMEOUT,
            limits=httpx.Limits(max_connections=None),
        )
        return cls(http=http, streams=streams, url=url, secret=secret)

    @classmethod
    def for_workspace(
        cls, url: str, secret: str | None, policy: OutboundPolicy
    ) -> SignalDaemon:
        """A daemon a workspace runs itself, through the guarded client.
        Raises `ValueError` for the server's own daemon's address."""
        if is_server_daemon(url):
            raise ValueError(
                "That address is this server's own Signal daemon, which a "
                "workspace connects to through the official Signal app only."
            )
        http = guarded_async_client(
            policy, follow_redirects=False, timeout=_RPC_TIMEOUT
        )
        streams = guarded_async_client(
            policy, follow_redirects=False, timeout=_RPC_TIMEOUT
        )
        return cls(http=http, streams=streams, url=url, secret=secret)

    async def aclose(self) -> None:
        await self._http.aclose()
        if self._streams is not self._http:
            await self._streams.aclose()

    async def call(
        self,
        method: str,
        params: Mapping[str, object],
        *,
        account: str | None,
        timeout: float,
        answer_limit: int,
    ) -> object:
        """Call `method` and return its result, or raise `SignalDaemonError`,
        with signal-cli's reason less anything like a phone number: it names
        recipients by number in some, and the error reaches logs.

        `account` is set last, so nothing in `params` can name another. A
        call for no account must not carry one in `params` either: a daemon
        holding exactly one account would take it as that one's.

        An answer over `answer_limit` bytes raises `SignalAnswerTooLarge`
        without the rest of it being read; one compressed, or not a JSON-RPC
        answer, raises `SignalAnswerUnreadable`.
        """
        payload: dict[str, object] = dict(params)
        if account is None:
            if "account" in payload:
                raise ValueError(
                    f"{method} names an account in its params; pass it as account="
                )
        else:
            payload["account"] = account
        request = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": method,
            "params": payload,
        }
        async with self._http.stream(
            "POST",
            f"{self._url}/api/v1/rpc",
            json=request,
            headers=self._headers,
            timeout=_timeouts(timeout),
        ) as response:
            _raise_for_status(response, method)
            if response.status_code == 201:
                return None
            _refuse_encoded(response, method)
            try:
                content = await read_capped(response.aiter_bytes(), answer_limit)
            except FileTooLarge as exc:
                raise SignalAnswerTooLarge(
                    response.status_code,
                    f"The Signal daemon's answer to {method} was over "
                    f"{answer_limit} bytes",
                    None,
                ) from exc
        if not content:
            return None
        try:
            body = json.loads(content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SignalAnswerUnreadable(
                response.status_code,
                f"signal-cli answered {method} with something that is not JSON",
                None,
            ) from exc
        if not isinstance(body, dict):
            raise SignalAnswerUnreadable(
                response.status_code,
                f"signal-cli answered {method} with a JSON-RPC body that is not an object",
                None,
            )
        error = body.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            raise SignalDaemonError(
                code if isinstance(code, int) else 0,
                redact_numbers(str(error.get("message") or "no reason given")),
                error.get("data"),
            )
        return body.get("result")

    async def events(
        self, account: str, last_event_id: str | None
    ) -> AsyncGenerator[SignalEvent]:
        """`account`'s events, from after `last_event_id` where signal-cli
        still has them, until the stream ends. Always for one account: a
        stream opened without one would carry every account's. Raises
        `SignalStreamSilent` once it sends nothing, keepalives included, for
        `STREAM_READ_TIMEOUT`."""
        if not account:
            raise ValueError("A Signal event stream is for one account")
        headers = {**self._headers, "Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        async with self._streams.stream(
            "GET",
            f"{self._url}/api/v1/events",
            params={"account": account},
            headers=headers,
            timeout=httpx.Timeout(
                _RPC_TIMEOUT, connect=CONNECT_TIMEOUT, read=STREAM_READ_TIMEOUT
            ),
        ) as response:
            _raise_for_status(response, "events")
            if response.status_code != 200:
                raise SignalDaemonError(
                    response.status_code,
                    f"signal-cli answered the event stream with HTTP {response.status_code}",
                    None,
                )
            _refuse_encoded(response, "events")
            try:
                async for event in _read_events(
                    _sse_lines(response.aiter_bytes(), EVENT_LIMIT), EVENT_LIMIT
                ):
                    yield event
            except httpx.ReadTimeout as exc:
                raise SignalStreamSilent(str(exc)) from exc

    async def version(self) -> str:
        result = await self.call(
            "version",
            {},
            account=None,
            timeout=_RPC_TIMEOUT,
            answer_limit=answer_limit_of("version"),
        )
        version = result.get("version") if isinstance(result, dict) else None
        if not isinstance(version, str):
            raise SignalDaemonError(0, "signal-cli did not say its version", result)
        return version

    async def list_accounts(self) -> list[SignalAccount]:
        return (await self.account_listing()).accounts

    async def check_accounts(self) -> list[SignalAccount]:
        """The accounts, for the check anyone setting up a connection can run
        against any daemon (`check_own_daemon`): read only to
        `SMALL_ANSWER_LIMIT`, some hundreds of accounts, more than a
        workspace's own daemon holds."""
        return (await self._account_listing(SMALL_ANSWER_LIMIT)).accounts

    async def account_listing(self) -> AccountListing:
        return await self._account_listing(answer_limit_of("listAccounts"))

    async def _account_listing(self, answer_limit: int) -> AccountListing:
        result = await self.call(
            "listAccounts",
            {},
            account=None,
            timeout=_RPC_TIMEOUT,
            answer_limit=answer_limit,
        )
        if not isinstance(result, list):
            raise SignalDaemonError(0, "signal-cli listed no accounts", result)
        accounts: list[SignalAccount] = []
        unreadable = 0
        for item in result:
            if not isinstance(item, dict):
                unreadable += 1
                continue
            raw = item.get("aci") or item.get("uuid")
            aci = normalize_aci(raw) if isinstance(raw, str) else None
            if aci is None:
                unreadable += 1
                continue
            number = item.get("number")
            accounts.append(
                SignalAccount(
                    number=number if isinstance(number, str) and number else None,
                    aci=aci,
                )
            )
        return AccountListing(accounts=accounts, unreadable=unreadable)

    async def start_link(self) -> str:
        result = await self.call(
            "startLink",
            {},
            account=None,
            timeout=_START_LINK_TIMEOUT,
            answer_limit=answer_limit_of("startLink"),
        )
        uri = result.get("deviceLinkUri") if isinstance(result, dict) else None
        if not isinstance(uri, str) or not uri:
            raise SignalDaemonError(0, "signal-cli gave no link address", None)
        return uri

    async def finish_link(self, link_uri: str, device_name: str) -> SignalAccount:
        result = await self.call(
            "finishLink",
            {"deviceLinkUri": link_uri, "deviceName": device_name},
            account=None,
            timeout=FINISH_LINK_TIMEOUT,
            answer_limit=answer_limit_of("finishLink"),
        )
        if not isinstance(result, dict):
            raise SignalDaemonError(
                0, "signal-cli did not say which account linked", None
            )
        raw = result.get("aci") or result.get("uuid")
        aci = normalize_aci(raw) if isinstance(raw, str) else None
        if aci is None:
            raise SignalDaemonError(
                0, "signal-cli gave no ACI for the linked account", None
            )
        number = result.get("number")
        return SignalAccount(
            number=number if isinstance(number, str) and number else None, aci=aci
        )

    async def delete_local_account_data(
        self, account: str
    ) -> Literal["deleted", "not_held"]:
        """Delete the daemon's copy of `account`: its keys, sessions and
        messages. `ignoreRegistered`, because without it signal-cli shuts the
        account down and then refuses, leaving the keys on disk.

        "deleted" once signal-cli says so. It opens the account's files
        itself, loaded or not, and makes an empty account to delete where it
        has none, so asking again succeeds. "not_held" when it answers that
        it has no such account or could not load it, and its account list,
        which names only the accounts it holds loaded, agrees: nothing was
        deleted, and the account's files may still be on its volume. Listed,
        the account is held, and the refusal is raised."""
        try:
            await self.call(
                "deleteLocalAccountData",
                {"ignoreRegistered": True},
                account=account,
                timeout=_RPC_TIMEOUT,
                answer_limit=answer_limit_of("deleteLocalAccountData"),
            )
        except SignalDaemonError as exc:
            if exc.code != INVALID_PARAMS:
                raise
            wanted = normalize_aci(account)
            if any(
                held.aci == wanted or held.number == account
                for held in await self.list_accounts()
            ):
                raise
            return "not_held"
        return "deleted"

    async def forget_contact(self, account: str, recipient: str) -> None:
        """Forget everything `account` keeps about `recipient`."""
        await self.call(
            "removeContact",
            {"recipient": recipient, "forget": True},
            account=account,
            timeout=_RPC_TIMEOUT,
            answer_limit=answer_limit_of("removeContact"),
        )

    def for_account(self, account: str) -> SignalAccountSession:
        if not account:
            raise ValueError("A Signal account session needs an account")
        return SignalAccountSession(self, account)


class SignalAccountSession:
    """One account on a daemon, limited to `MESSAGING_METHODS`."""

    def __init__(self, daemon: SignalDaemon, account: str) -> None:
        self._daemon = daemon
        self.account = account

    async def call(
        self,
        method: str,
        params: Mapping[str, object],
        *,
        timeout: float = _RPC_TIMEOUT,
        answer_limit: int | None = None,
    ) -> object:
        """A messaging call for this account. A send carrying files waits as
        long as uploading them at `_SLOWEST_UPLOAD_BYTES_PER_SECOND` takes.
        Its answer is read to `answer_limit` where the caller sizes it
        (`getAttachment`, to the file cap), and to what the call can answer
        (`answer_limit_of`) otherwise."""
        if method not in MESSAGING_METHODS:
            raise PermissionError(
                f"A Signal bridge may not call {method}: only messaging calls "
                "go through an account session"
            )
        if method == "updateGroup" and not set(params) <= _ACCEPT_INVITE_PARAMS:
            raise PermissionError(
                "A Signal bridge may call updateGroup only to accept an invite "
                f"(groupId alone), not with {sorted(set(params) - _ACCEPT_INVITE_PARAMS)}"
            )
        if method == "send":
            timeout = max(timeout, _upload_timeout(params.get("attachment")))
        return await self._daemon.call(
            method,
            params,
            account=self.account,
            timeout=timeout,
            answer_limit=answer_limit_of(method)
            if answer_limit is None
            else answer_limit,
        )

    def events(self, last_event_id: str | None) -> AsyncGenerator[SignalEvent]:
        return self._daemon.events(self.account, last_event_id)


def _timeouts(timeout: float) -> httpx.Timeout:
    return httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT, timeout))


def _upload_timeout(attachments: object) -> float:
    """How long a send carrying `attachments` (data addresses) is given."""
    if not isinstance(attachments, list):
        return _RPC_TIMEOUT
    size = sum(len(a) for a in attachments if isinstance(a, str))
    return _RPC_TIMEOUT + size / _SLOWEST_UPLOAD_BYTES_PER_SECOND


def _refuse_encoded(response: httpx.Response, method: str) -> None:
    """An answer must come as it is: one compressed would be inflated,
    whatever size it inflates to, before any limit could see it. Once this
    passes, httpx has nothing to decode, so its bytes are the bytes sent."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity"):
        raise SignalAnswerUnreadable(
            response.status_code,
            f"The Signal daemon answered {method} compressed ({encoding}), "
            "which Switch doesn't read. Turn compression off in the proxy in "
            "front of it.",
            None,
        )


def _raise_for_status(response: httpx.Response, method: str) -> None:
    if response.status_code == 401:
        raise SignalDaemonUnauthorized(
            401,
            "The Signal daemon refused the secret. Check the daemon's token.",
            None,
        )
    if response.status_code == 421:
        raise SignalHostRefused(
            421,
            "signal-cli refused the request's Host header. Put it behind a proxy "
            "that sets Host to localhost, or bind it to 0.0.0.0.",
            None,
        )
    if response.status_code in (502, 503):
        raise SignalDaemonUnavailable(
            response.status_code,
            f"The Signal daemon's proxy answered {method} with HTTP "
            f"{response.status_code}: signal-cli is down or still starting",
            None,
        )
    if response.status_code == 504:
        raise SignalAnswerLost(
            504,
            f"The Signal daemon's proxy gave up waiting for signal-cli to "
            f"answer {method} (HTTP 504)",
            None,
        )
    if response.status_code not in (200, 201):
        raise SignalDaemonError(
            response.status_code,
            f"The Signal daemon answered {method} with HTTP {response.status_code}",
            None,
        )


async def _sse_lines(
    chunks: AsyncIterator[bytes], limit: int
) -> AsyncIterator[str | None]:
    """The lines of an event stream's bytes, each without its newline. A line
    over `limit` bytes is not kept: it comes out as None once it ends."""
    line = bytearray()
    dropping = False
    async for chunk in chunks:
        start = 0
        while True:
            end = chunk.find(b"\n", start)
            if end < 0:
                if not dropping:
                    line += chunk[start:]
                    if len(line) > limit:
                        line.clear()
                        dropping = True
                break
            if not dropping:
                line += chunk[start:end]
            if dropping or len(line) > limit:
                yield None
            else:
                yield line.decode("utf-8", errors="replace")
            line.clear()
            dropping = False
            start = end + 1


async def _read_events(
    lines: AsyncIterator[str | None], limit: int
) -> AsyncIterator[SignalEvent]:
    """Server-Sent Events as signal-cli writes them (`id:`, `event:`, `data:`
    lines and a blank line after each event; a line starting `:` keeps the
    connection alive), read into `SignalEvent`s. An event whose data is not
    signal-cli's shape, or is over `limit` bytes (a line too long to keep is
    None), is logged and skipped."""
    event_id: str | None = None
    data: list[str] = []
    size = 0
    too_large = False
    async for raw in lines:
        if raw is None:
            too_large = True
            continue
        line = raw.rstrip("\r")
        if line == "":
            if too_large:
                logger.error(
                    "Skipping Signal event %s: it is over %d bytes", event_id, limit
                )
            elif data:
                event = _parse_event(event_id, "\n".join(data))
                if event is not None:
                    yield event
            event_id, data, size, too_large = None, [], 0, False
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "id":
            event_id = value or None
        elif field == "data" and not too_large:
            size += len(value)
            if size > limit:
                too_large, data = True, []
            else:
                data.append(value)


def _parse_event(event_id: str | None, data: str) -> SignalEvent | None:
    try:
        payload: Any = json.loads(data)
    except json.JSONDecodeError:
        logger.error("Skipping Signal event %s: its data is not JSON", event_id)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("account"), str):
        logger.error("Skipping Signal event %s: it names no account", event_id)
        return None
    envelope = payload.get("envelope")
    exception = payload.get("exception")
    return SignalEvent(
        id=event_id,
        account=payload["account"],
        envelope=envelope if isinstance(envelope, dict) else None,
        exception=exception if isinstance(exception, dict) else None,
    )

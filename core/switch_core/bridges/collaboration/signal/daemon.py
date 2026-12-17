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
from typing import Any
from urllib.parse import urlsplit

import httpx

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

#: The origins of the server's own daemons, as `for_server` registered them.
_server_daemons: dict[str, tuple[str, int]] = {}

_BARE_UUID = re.compile(r"^[0-9a-f]{32}$")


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
        self, *, http: httpx.AsyncClient, url: str, secret: str | None
    ) -> None:
        self._http = http
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {secret}"} if secret else {}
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
        return cls(http=http, url=url, secret=secret)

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
        return cls(http=http, url=url, secret=secret)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call(
        self,
        method: str,
        params: Mapping[str, object],
        *,
        account: str | None,
        timeout: float,
    ) -> object:
        """Call `method` and return its result, or raise `SignalDaemonError`.

        `account` is set last, so nothing in `params` can name another. A
        call for no account must not carry one in `params` either: a daemon
        holding exactly one account would take it as that one's.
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
        response = await self._http.post(
            f"{self._url}/api/v1/rpc",
            json=request,
            headers=self._headers,
            timeout=timeout,
        )
        _raise_for_status(response, method)
        if response.status_code == 201 or not response.content:
            return None
        try:
            body = response.json()
        except json.JSONDecodeError as exc:
            raise SignalDaemonError(
                response.status_code,
                f"signal-cli answered {method} with something that is not JSON",
                None,
            ) from exc
        if not isinstance(body, dict):
            raise SignalDaemonError(
                response.status_code,
                f"signal-cli answered {method} with a JSON-RPC body that is not an object",
                None,
            )
        error = body.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            raise SignalDaemonError(
                code if isinstance(code, int) else 0,
                str(error.get("message") or "no reason given"),
                error.get("data"),
            )
        return body.get("result")

    async def events(
        self, account: str, last_event_id: str | None
    ) -> AsyncGenerator[SignalEvent]:
        """`account`'s events, from after `last_event_id` where signal-cli
        still has them, until the stream ends. Always for one account: a
        stream opened without one would carry every account's. Raises
        `httpx.ReadTimeout` once it sends nothing, keepalives included, for
        `STREAM_READ_TIMEOUT`."""
        if not account:
            raise ValueError("A Signal event stream is for one account")
        headers = {**self._headers, "Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        async with self._http.stream(
            "GET",
            f"{self._url}/api/v1/events",
            params={"account": account},
            headers=headers,
            timeout=httpx.Timeout(_RPC_TIMEOUT, read=STREAM_READ_TIMEOUT),
        ) as response:
            if response.status_code != 200:
                await response.aread()
            _raise_for_status(response, "events")
            if response.status_code != 200:
                raise SignalDaemonError(
                    response.status_code,
                    f"signal-cli answered the event stream with HTTP {response.status_code}",
                    None,
                )
            async for event in _read_events(response.aiter_lines()):
                yield event

    async def version(self) -> str:
        result = await self.call("version", {}, account=None, timeout=_RPC_TIMEOUT)
        version = result.get("version") if isinstance(result, dict) else None
        if not isinstance(version, str):
            raise SignalDaemonError(0, "signal-cli did not say its version", result)
        return version

    async def list_accounts(self) -> list[SignalAccount]:
        return (await self.account_listing()).accounts

    async def account_listing(self) -> AccountListing:
        result = await self.call("listAccounts", {}, account=None, timeout=_RPC_TIMEOUT)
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
            "startLink", {}, account=None, timeout=_START_LINK_TIMEOUT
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

    async def delete_local_account_data(self, account: str) -> None:
        """Delete the daemon's copy of `account`: its keys, sessions and
        messages. `ignoreRegistered`, because without it signal-cli shuts the
        account down and then refuses, leaving the keys on disk.

        An account the daemon no longer has is already deleted, so asking
        again succeeds; signal-cli's "no such account" is taken at its word
        only once the account list agrees."""
        try:
            await self.call(
                "deleteLocalAccountData",
                {"ignoreRegistered": True},
                account=account,
                timeout=_RPC_TIMEOUT,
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

    async def forget_contact(self, account: str, recipient: str) -> None:
        """Forget everything `account` keeps about `recipient`."""
        await self.call(
            "removeContact",
            {"recipient": recipient, "forget": True},
            account=account,
            timeout=_RPC_TIMEOUT,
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
    ) -> object:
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
        return await self._daemon.call(
            method, params, account=self.account, timeout=timeout
        )

    def events(self, last_event_id: str | None) -> AsyncGenerator[SignalEvent]:
        return self._daemon.events(self.account, last_event_id)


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
    if response.status_code not in (200, 201):
        raise SignalDaemonError(
            response.status_code,
            f"The Signal daemon answered {method} with HTTP {response.status_code}",
            None,
        )


async def _read_events(lines: AsyncIterator[str]) -> AsyncIterator[SignalEvent]:
    """Server-Sent Events as signal-cli writes them (`id:`, `event:`, `data:`
    lines and a blank line after each event; a line starting `:` keeps the
    connection alive), read into `SignalEvent`s. An event whose data is not
    signal-cli's shape is logged and skipped."""
    event_id: str | None = None
    data: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if line == "":
            if data:
                event = _parse_event(event_id, "\n".join(data))
                if event is not None:
                    yield event
            event_id, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "id":
            event_id = value or None
        elif field == "data":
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

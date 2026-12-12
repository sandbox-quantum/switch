"""Keeps people's requests from taking a process's database pool.

Every gateway request that reads or writes takes a connection from the pool
the process's own work uses: renewing its lease, recording its controllers'
connections, storing and delivering agents' events. Nothing else bounds how
many requests a client runs at once, so a client that sends enough of them
together fills the pool, and the process's own work waits behind them. A
lease that lapses drops the agents the process holds. Switch Console's
sidebar did it by accident, reading every agent at once (switch #1983); a
client could do it on purpose.

This middleware lets at most `limit` gateway requests run at once in this
process, which leaves the rest of the pool to the process's own work, and at
most `per_caller` of them for any one caller, so a few callers cannot take the
share everyone's requests run in. Requests without a valid session or a cloud
controller's bearer run in a smaller budget of their own (`anonymous`), so
however many addresses send them, signed-in people still find turns. A
request past any of these waits its turn, in order, for up to `WAIT_S`. Past
that it is answered at once: 429 when its caller has too many running, 503
when the anonymous budget or the process is full. Long-lived streams are not
counted: they hold no connection while they wait for news.

A request holds its turns while its body arrives, so its body has to arrive
within `body_timeout_s` of the turn being taken. One that does not is answered
408 and gives its turns back: a client trickling bodies in cannot sit on them.

A read (GET or HEAD) also runs under a statement timeout
(`db/statement_timeout.py`), which every session it opens gets. A read that
slow is a bug or someone loading the database on purpose, and its client gave
up long before. Writes run without one: some do a workspace's worth of work in
one statement. So do the few GET routes that write, which carry
`writes_on_get`: the sign-in and connection callbacks, which a sign-in
provider sends the browser back to with a GET, as OAuth and OIDC do. A
request a statement timeout stopped is answered 503.

The caller is the person a session cookie names, once its signature checks
out, or the cloud controller when its bearer token is the one configured, or
else the address the request came from, with an IPv6 address counted as its
/64 as the sign-in limits do (`login_limits.py`): one client is commonly given
a whole /64. No other gateway route takes a bearer token, so any other one is
counted against its address: a client that sends a new random token with
every request still waits in one line.
Behind a proxy every request without a valid session comes from the proxy's
address and they share one line. That only slows sign-ins on this process:
the requests of signed-in people run in lines of their own. The state is this
process's own, as its pool is.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import secrets
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from switch_core.db.statement_timeout import (
    lift_statement_timeout,
    statement_timeout,
    timed_out,
)
from switch_core.gateway.auth import session_subject
from switch_core.keys import Keyring
from switch_core.observability.catalogue import GATEWAY_TURNED_AWAY
from switch_core.observability.metrics import metrics

logger = logging.getLogger(__name__)

# How long a request waits for its turn before it is answered at once. The
# wait and the request after it have to fit inside the timeout of the proxies
# in front of switch-core: the tailnet's ingress gives up after about 10 s.
WAIT_S = 3.0
RETRY_AFTER_S = 1
# How often a caller that keeps being turned away is named in the log.
_LOG_EVERY_S = 60.0

# Routes that stay open for as long as their client is there, relative to the
# gateway's mount, by the name their metrics carry. They wait for news holding
# no connection; how many one caller and this process hold is bounded instead
# (`gateway/stream_caps.py`).
STREAMS = {"/chats/events": "chat_events", "/chats/activity/events": "chat_activity"}
_READS = frozenset({"GET", "HEAD"})
# The prefix of a caller known only by the address its request came from.
ADDRESS = "address:"


class _BodyTooSlow(HTTPException):
    """Raised from `receive` when a request's body is still arriving at its
    deadline. An HTTPException, so FastAPI answers it as it is rather than
    as a body it could not parse."""

    def __init__(self, timeout_s: float) -> None:
        super().__init__(
            status_code=408,
            detail=(
                f"The request did not finish arriving within {timeout_s:g} "
                "seconds, so Switch stopped waiting for it. Send it again."
            ),
        )


@dataclass(eq=False)
class _Line:
    """`slots` turns, handed out in the order they were asked for."""

    slots: int
    running: int = 0
    waiting: deque[asyncio.Future[None]] = field(default_factory=deque)

    async def take(self, wait_s: float) -> bool:
        """Take a turn, waiting up to `wait_s` for one. False when none came."""
        if self.running < self.slots and not self.waiting:
            self.running += 1
            return True
        if wait_s <= 0:
            return False
        turn = asyncio.get_running_loop().create_future()
        self.waiting.append(turn)
        try:
            async with asyncio.timeout(wait_s):
                await turn
        except TimeoutError:
            if turn.done() and not turn.cancelled():
                # Handed a turn as the wait ran out: it is this request's.
                return True
            with contextlib.suppress(ValueError):
                self.waiting.remove(turn)
            return False
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled():
                # Handed a turn as the request went away: the next one has it.
                self.give_back()
            else:
                with contextlib.suppress(ValueError):
                    self.waiting.remove(turn)
            raise
        return True

    def give_back(self) -> None:
        while self.waiting:
            turn = self.waiting.popleft()
            if not turn.done():
                turn.set_result(None)
                return
        if self.running > 0:
            self.running -= 1

    @property
    def idle(self) -> bool:
        return self.running == 0 and not self.waiting


def caller_key(
    scope: Scope,
    keyring: Keyring,
    controller_auth: Mapping[str, bytes] | None = None,
) -> str:
    """Who a request or socket is counted against: the person its session
    cookie names, once the signature checks out, else a cloud controller when
    it carries that controller's exact `Authorization` header (each its own
    caller, by name), else the address it came from. Any other bearer token
    counts as its address, so a client can't make itself new callers by
    sending made-up tokens."""
    token = HTTPConnection(scope).cookies.get("switch_auth")
    if token:
        subject = session_subject(token, keyring)
        if subject is not None:
            return f"user:{subject}"
    if controller_auth:
        for name, value in scope.get("headers", []):
            if name != b"authorization":
                continue
            found = None
            for caller, expected in controller_auth.items():
                if secrets.compare_digest(value, expected):
                    found = caller
            if found is not None:
                return found
    client = scope.get("client")
    return ADDRESS + (_counted_address(client[0]) if client else "unknown")


def _counted_address(host: str) -> str:
    """The address a caller is counted as: an IPv6 address as its /64, and
    an IPv4 address mapped into IPv6 as the IPv4 address."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(address), 64), strict=False))
    return str(address)


def controller_bearers(settings: Any) -> dict[str, str]:
    """The cloud controllers' bearers, by the caller each counts as: v1's
    controller (`token`) and the box workers (`box_controller_token`)."""
    if settings is None:
        return {}
    out = {"cloud-controller": settings.token.get_secret_value()}
    if settings.box_controller_token is not None:
        out["box-controller"] = settings.box_controller_token.get_secret_value()
    return out


async def writes_on_get() -> None:
    """Marks a GET route that writes, so it runs without the read timeout.

    A route dependency (`dependencies=[Depends(writes_on_get)]`), which
    FastAPI runs before the route's other dependencies and so before its
    first transaction. `test_admission.py` checks every gateway callback has it.
    """
    lift_statement_timeout()


def route_path(scope: Scope) -> str:
    """The path below the gateway's mount (`/gateway`)."""
    path = scope.get("path") or ""
    root = scope.get("root_path") or ""
    return path[len(root) :] if root and path.startswith(root) else path


class GatewayAdmission:
    def __init__(
        self,
        app: ASGIApp,
        *,
        limit: int,
        per_caller: int,
        anonymous: int,
        body_timeout_s: float,
        read_timeout: str,
        keyring: Keyring,
        controller_token: str | None = None,
        controller_tokens: Mapping[str, str] | None = None,
    ) -> None:
        self.app = app
        self.limit = limit
        self.per_caller = per_caller
        self.anonymous = anonymous
        self.body_timeout_s = body_timeout_s
        self.read_timeout = read_timeout
        self._keyring = keyring
        tokens = dict(controller_tokens or {})
        if controller_token:
            tokens.setdefault("cloud-controller", controller_token)
        self._controller_auth = {
            caller: f"Bearer {value}".encode() for caller, value in tokens.items()
        }
        self._process = _Line(limit)
        self._anonymous = _Line(anonymous)
        self._callers: dict[str, _Line] = {}
        self._named: dict[str, float] = {}

    def caller(self, scope: Scope) -> str:
        """Who a request's turns are counted against."""
        return caller_key(scope, self._keyring, self._controller_auth)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or route_path(scope) in STREAMS:
            await self.app(scope, receive, send)
            return
        caller = self.caller(scope)
        started = time.monotonic()
        line = self._callers.get(caller)
        if line is None:
            line = self._callers[caller] = _Line(self.per_caller)
        lines = [(line, "caller")]
        if caller.startswith(ADDRESS):
            lines.append((self._anonymous, "anonymous"))
        lines.append((self._process, "process"))
        taken: list[_Line] = []
        try:
            for each, reason in lines:
                left = WAIT_S - (time.monotonic() - started)
                if not await each.take(left if taken else WAIT_S):
                    await self._turn_away(scope, send, caller, reason)
                    return
                taken.append(each)
            await self._serve(scope, receive, send, caller)
        finally:
            for each in reversed(taken):
                each.give_back()
            if line.idle and self._callers.get(caller) is line:
                del self._callers[caller]

    async def _serve(
        self, scope: Scope, receive: Receive, send: Send, caller: str
    ) -> None:
        started = False
        arrived = False
        deadline = asyncio.get_running_loop().time() + self.body_timeout_s

        async def noting_start(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        async def arriving_in_time() -> Message:
            nonlocal arrived
            if arrived or started:
                return await receive()
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError:
                self._note(scope, caller, "slow_body")
                raise _BodyTooSlow(self.body_timeout_s) from None
            if message["type"] != "http.request" or not message.get("more_body"):
                arrived = True
            return message

        limit = self.read_timeout if scope.get("method") in _READS else None
        try:
            with statement_timeout(limit):
                await self.app(scope, arriving_in_time, noting_start)
        except _BodyTooSlow as exc:
            if started:
                raise
            await _answer(send, exc.status_code, exc.detail)
        except Exception as exc:
            # Whatever bound the limit, the read timeout or Postgres's own: a
            # stopped statement is a busy server to the client, never a 500.
            if started or not timed_out(exc):
                raise
            logger.warning(
                "A statement of %s %s ran past its statement timeout and was stopped",
                scope.get("method"),
                route_path(scope),
            )
            await _answer(
                send,
                503,
                "This took longer than Switch allows, so it was stopped. "
                "Try again in a moment.",
            )

    def _note(self, scope: Scope, caller: str, reason: str) -> None:
        metrics().increment(GATEWAY_TURNED_AWAY, {"reason": reason})
        now = time.monotonic()
        if now - self._named.get(caller, -_LOG_EVERY_S) < _LOG_EVERY_S:
            return
        self._named[caller] = now
        # Bounded by the callers turned away in the last minute.
        self._named = {c: t for c, t in self._named.items() if now - t < _LOG_EVERY_S}
        why = {
            "caller": f"it already had {self.per_caller} running",
            "anonymous": (
                f"this process already had {self.anonymous} gateway requests "
                "without a session running"
            ),
            "process": f"this process already had {self.limit} gateway requests running",
            "slow_body": (
                f"its body had not arrived {self.body_timeout_s:g} s after it "
                "got its turn"
            ),
        }[reason]
        logger.warning(
            "Turned away a request to %s from %s: %s", route_path(scope), caller, why
        )

    async def _turn_away(
        self, scope: Scope, send: Send, caller: str, reason: str
    ) -> None:
        self._note(scope, caller, reason)
        if reason == "caller":
            await _answer(
                send,
                429,
                "You have too many requests running at once. Try again in a moment.",
            )
        elif reason == "anonymous":
            await _answer(
                send,
                503,
                "Switch is busy with requests from people who are not signed in. "
                "Try again in a moment.",
            )
        else:
            await _answer(send, 503, "Switch is busy right now. Try again in a moment.")


async def _answer(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"retry-after", str(RETRY_AFTER_S).encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})

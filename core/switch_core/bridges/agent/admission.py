"""Keeps agents' and controllers' requests from taking a process's database
pool.

Every request to the agent bridge takes connections from the pool the
process's own work uses: renewing its lease, recording its controllers'
connections, storing and delivering agents' events. The gateway bounds its own
requests (`gateway/admission.py`); this does the same for the agent bridge's:
at most `limit` of its requests run at once in this process, and at most
`per_caller` for any one caller. A request past either waits its turn, in
order, for up to `WAIT_S`, and is then answered at once: 429 when its caller
has too many running, 503 when the process does, both with `Retry-After` and
the `busy` refusal agent clients read from the open gate (`open_gate.py`).

The caller is the bearer token, and on an agent's own routes the agent the
path names as well, so a controller acting for many agents waits in a line for
each of them. A request with no bearer token counts as its address. Sockets,
long polls and the MCP event stream are not counted: they hold no connection
while they wait for news. How many long polls an agent holds is bounded
instead (`long_polls.py`), and so are the lookups made for tokens nobody has seen
succeed (`TokenLookups`). The state is this process's own, as its pool is.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator

from starlette.types import ASGIApp, Receive, Scope, Send

from switch_core.gateway.admission import RETRY_AFTER_S, WAIT_S, _Line
from switch_core.observability.catalogue import AGENT_REQUESTS_TURNED_AWAY
from switch_core.observability.metrics import metrics
from switch_core.open_gate import refuse_busy
from switch_core.refusal_breaker import bearer_caller

logger = logging.getLogger(__name__)

# How often a caller that keeps being turned away is named in the log.
_LOG_EVERY_S = 60.0
_COUNTED_PREFIXES = ("/agents/", "/agent-sessions/", "/mcp", "/v1/")
_AGENT_ROUTE = re.compile(r"^/agents/([^/]+)/")
_LONG_POLLS = re.compile(r"^/agents/[^/]+/(events|notifications|rooms/[^/]+/events)$")
# Past this many tokens remembered as having succeeded, the oldest is
# forgotten: about the most agents one deployment has been tested with.
_VOUCHED_MAX = 10_000


def counted(scope: Scope) -> bool:
    """Whether a request runs under admission: an HTTP request to the agent
    bridge that is not a long poll or the MCP event stream."""
    if scope["type"] != "http":
        return False
    path = scope.get("path", "")
    if not path.startswith(_COUNTED_PREFIXES):
        return False
    if scope.get("method") == "GET" and (
        _LONG_POLLS.match(path) or path.rstrip("/") == "/mcp"
    ):
        return False
    return True


def caller_of(scope: Scope) -> str:
    """Who a request's turns are counted against: its bearer token, with the
    agent its path names on an agent's routes, else its address."""
    token = bearer_caller(scope)
    if token is None:
        client = scope.get("client")
        return f"address:{client[0] if client else 'unknown'}"
    agent = _AGENT_ROUTE.match(scope.get("path", ""))
    caller = f"token:{token[:16]}"
    return f"{caller}:{agent.group(1)}" if agent else caller


class AgentAdmission:
    def __init__(self, app: ASGIApp, *, limit: int, per_caller: int) -> None:
        self.app = app
        self.limit = limit
        self.per_caller = per_caller
        self._process = _Line(limit)
        self._callers: dict[str, _Line] = {}
        self._named: dict[str, float] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not counted(scope):
            await self.app(scope, receive, send)
            return
        caller = caller_of(scope)
        started = time.monotonic()
        line = self._callers.get(caller)
        if line is None:
            line = self._callers[caller] = _Line(self.per_caller)
        try:
            took_caller = await line.take(WAIT_S)
        except BaseException:
            self._drop_if_idle(caller, line)
            raise
        if not took_caller:
            self._drop_if_idle(caller, line)
            await self._turn_away(scope, receive, send, caller, "caller")
            return
        try:
            left = WAIT_S - (time.monotonic() - started)
            took_process = await self._process.take(left)
            if took_process:
                try:
                    await self.app(scope, receive, send)
                finally:
                    self._process.give_back()
        finally:
            line.give_back()
            self._drop_if_idle(caller, line)
        if not took_process:
            await self._turn_away(scope, receive, send, caller, "process")

    def _drop_if_idle(self, caller: str, line: _Line) -> None:
        if line.idle and self._callers.get(caller) is line:
            del self._callers[caller]

    async def _turn_away(
        self, scope: Scope, receive: Receive, send: Send, caller: str, reason: str
    ) -> None:
        metrics().increment(AGENT_REQUESTS_TURNED_AWAY, {"reason": reason})
        now = time.monotonic()
        if now - self._named.get(caller, -_LOG_EVERY_S) >= _LOG_EVERY_S:
            self._named[caller] = now
            # Bounded by the callers turned away in the last minute.
            self._named = {
                c: t for c, t in self._named.items() if now - t < _LOG_EVERY_S
            }
            logger.warning(
                "Turned away a request to %s from %s: %s",
                scope.get("path", ""),
                caller,
                f"it already had {self.per_caller} running"
                if reason == "caller"
                else f"this process already had {self.limit} agent requests running",
            )
        if reason == "caller":
            await refuse_busy(
                scope,
                receive,
                send,
                status=429,
                message=f"This credential already has {self.per_caller} requests "
                "running at once, the most Switch runs for one.",
                retry_after_s=RETRY_AFTER_S,
            )
        else:
            await refuse_busy(
                scope,
                receive,
                send,
                status=503,
                message="Switch is running as many requests as it can take right now.",
                retry_after_s=RETRY_AFTER_S,
            )


class TokenLookupsBusy(Exception):
    """As many lookups of unknown tokens are running as this process allows."""


class TokenLookups:
    """Bounds the database lookups this process makes for bearer tokens it has
    not seen succeed. One shared by every door into the agent bridge.

    A token that resolved here is remembered, by its hash, as vouched for, and
    its later lookups (once the token cache has let it go) run without waiting
    on the bound. Any other lookup takes one of `limit` turns, waiting in
    order for up to `wait_s`, and is refused when none comes: a stream of
    made-up tokens holds at most that many connections, a caller with a token
    seen here is not held behind it, and the agents reconnecting after a
    restart, when no token has been seen yet, are looked up a few at a time
    rather than refused.
    """

    def __init__(self, *, limit: int, wait_s: float) -> None:
        self.limit = limit
        self._wait_s = wait_s
        self._line = _Line(limit)
        self._vouched: OrderedDict[str, None] = OrderedDict()

    def vouched(self, token_hash: str) -> bool:
        return token_hash in self._vouched

    def vouch(self, token_hash: str) -> None:
        self._vouched[token_hash] = None
        self._vouched.move_to_end(token_hash)
        while len(self._vouched) > _VOUCHED_MAX:
            self._vouched.popitem(last=False)

    def forget(self, token_hash: str) -> None:
        self._vouched.pop(token_hash, None)

    @contextlib.asynccontextmanager
    async def unknown(self) -> AsyncIterator[None]:
        """Run one lookup of a token not vouched for, or raise
        `TokenLookupsBusy` when no turn came within the wait."""
        if not await self._line.take(self._wait_s):
            metrics().increment(AGENT_REQUESTS_TURNED_AWAY, {"reason": "token_lookup"})
            raise TokenLookupsBusy
        try:
            yield
        finally:
            self._line.give_back()

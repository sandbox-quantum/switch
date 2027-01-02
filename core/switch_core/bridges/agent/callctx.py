"""The call context shared by both agent-facing front doors (CHOO-1857/490).

An operation needs two things about its caller: which agent is making it, and
which session or connection it belongs to. Over MCP both come from the FastMCP
transport; over HTTP they come from the bearer token and the `connection_id` on
the request. Everything above this indirection is written once and served by
both doors, which is what keeps them from drifting apart.

`session_key` is deliberately vague about what it identifies: an MCP transport
session today, a connection id over HTTP. Both are "the thing that owns the
room binding", and operations only ever compare them for equality.

`session` is the narrower fact, and is set only when the caller named an SDK
session rather than a bare connection. It is what a room-scoped operation
prefers, because a connection shared by several sessions cannot answer "which
room did *this* caller mean".
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass

from switch_core.logging_context import (
    LogContext,
    bind_log_context,
    restore_unless_finalising,
    unbind_log_context,
)
from switch_core.telemetry.attribution import attributed


@dataclass(frozen=True)
class CallerSession:
    """The SDK session a caller named, resolved and fenced by the front door.

    `room_id` is the room that session is working in — the session's own,
    rather than whatever its connection happens to cover, which is the
    distinction that lets several sessions of one agent share a connection.
    None when it is in no room, or in more than one.

    The fence travels with it so an operation that *changes* the binding writes
    it back through the same guarded path the door read it through, instead of
    a second, weaker way into the session row.

    `placed_by_controller` is set when an agent controller named the room
    (`X-Switch-Room-Id`) rather than Switch recording it. Switch keeps no
    record of such a session, so a call naming no room means the controller
    had none for it, which is a different fault to report than a session that
    never connected.
    """

    id: str
    host_id: str
    epoch: str
    room_id: str | None
    placed_by_controller: bool


@dataclass(frozen=True)
class CallContext:
    agent_id: str
    session_key: str | None
    session: CallerSession | None
    # The sender's key for a room post this call makes (`X-Switch-Client-Txn-Id`):
    # the agent's host keys every post, so a post resent after Switch restarted
    # is the one already made, never a second. Set only by the HTTP door.
    client_txn_id: str | None = None
    # The address the caller reached Switch at, scheme and host
    # (`switch_url_of`): an agent on a cloud box reaches it at a private
    # address, one on a laptop at another, so this is the one address the
    # caller is known to reach. Each front door sets it from its request.
    switch_url: str | None = None


@dataclass(frozen=True)
class _CallContextToken:
    """Undoes both the call context and the log context it also bound."""

    call: Token[CallContext | None]
    log: Token[LogContext]


_current: ContextVar[CallContext | None] = ContextVar(
    "switch_call_context", default=None
)


def switch_url_of(scheme: str, netloc: str) -> str:
    """The address a request reached Switch at, from its URL's scheme and
    host: http(s), and a socket's ws(s) as the http(s) it upgraded from."""
    web = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    return f"{web}://{netloc}"


def set_call_context(context: CallContext) -> _CallContextToken:
    """Bind the caller for the duration of one operation. Returns a reset token.

    The calling agent is bound for logging at the same time — this is the one
    place both front doors already name their caller, so it is the cheapest
    place to make every line an operation emits attributable.
    """
    return _CallContextToken(
        call=_current.set(context),
        log=bind_log_context(agent_id=context.agent_id),
    )


def reset_call_context(token: _CallContextToken) -> None:
    unbind_log_context(token.log)
    _current.reset(token.call)


def current_call_context() -> CallContext | None:
    return _current.get()


@contextmanager
def call_context(context: CallContext) -> Iterator[None]:
    """Bind `context` for the block and restore both tokens on the way out.

    The one caller-facing way to use `set_call_context`/`reset_call_context`:
    a front door binds the caller for an operation call that it does not
    control the internals of, so the call may suspend and never resume — the
    caller's coroutine dropped and finalised by the garbage collector rather
    than completed. `restore_unless_finalising` skips the reset pair in that
    case instead of raising trying to reset a token from the wrong context.
    """
    token = set_call_context(context)
    with (
        restore_unless_finalising(lambda: reset_call_context(token)),
        attributed("agent", person=None),
    ):
        yield

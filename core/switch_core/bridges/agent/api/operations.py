"""HTTP front door for the agent operations (CHOO-1857 / CHOO-490).

`POST /agents/{agent_id}/ops/{operation}` with the operation's arguments as the
JSON body. Operation names are exactly the MCP tool names — one vocabulary, so
a local runtime translating between the two is `POST /ops/${toolName}` and
nothing more.

Both front doors are built from the **same** registry: this one dispatches into
it, and the MCP server registers its tools from it. Parity is therefore
structural — an operation is reachable through both doors the moment it exists,
and neither can quietly fall behind the other.

What is deliberately NOT here: media upload/download (multipart and binary, so
HTTP semantics matter), the event stream, connection lifecycle and
registration. Those are not agent tools.
"""

from __future__ import annotations

import inspect
import logging
import re
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.auth import ControllerPrincipal, get_agent_from_scope
from switch_core.bridges.agent.callctx import (
    CallContext,
    CallerSession,
    call_context,
    switch_url_of,
)
from switch_core.bridges.agent.dependencies import get_protocol, get_session_factory
from switch_core.bridges.agent.operations import all_operations, get_operation
from switch_core.bridges.agent.operations.context import (
    bound_rooms,
    classify_posting_room,
)
from switch_core.bridges.agent.operations.workspace_invites import (
    InvitationLimitReached,
)
from switch_core.bridges.agent.protocol.agent_connections import (
    MAX_ID_LENGTH,
    UnknownConnectionError,
)
from switch_core.bridges.agent.protocol.agent_core import (
    AgentClientNotRunning,
    AgentCore,
)
from switch_core.tenant_context import current_tenant_id
from switch_core.bridges.agent.sandbox_isolation import (
    enforce_sandbox_before_operation,
    filter_sandbox_result,
    resolve_agent_sandbox_scope,
)
from switch_core.bridges.collaboration.error_kind import classify_bridge_error
from switch_core.bridges.collaboration.models import BridgeOperationError
from switch_core.budgets import BudgetExceeded
from switch_core.db.models import Agent
from switch_core.delivery.fan_out import ReachRefused
from switch_core.delivery.send_limits import MessageTooLong, SendRateLimited
from switch_core.observability.catalogue import (
    BRIDGE_CALL_DURATION,
    BRIDGE_ERRORS,
    BRIDGE_EVENTS_IN,
)
from switch_core.observability.metrics import metrics
from switch_core.room_service import MembershipFixed
from switch_core.transport.content import cross_room_post_content
from switch_core.trust.client import GuardrailBlockedError

logger = logging.getLogger(__name__)


class UnknownOperationError(Exception):
    def __init__(self, name: str, known: list[str]) -> None:
        super().__init__(
            f"unknown operation {name!r}; expected one of: {', '.join(sorted(known))}"
        )
        self.name = name


class BadArgumentsError(Exception):
    """The body did not match the operation's parameters."""


def refusal_status(exc: Exception) -> int | None:
    """The status an operation's refusal is answered with, over HTTP or on a
    controller's socket; None for an exception that is a failure instead."""
    if isinstance(exc, UnknownOperationError):
        return 404
    if isinstance(exc, BadArgumentsError):
        return 400
    if isinstance(exc, BudgetExceeded | SendRateLimited | InvitationLimitReached):
        return 429
    if isinstance(exc, MessageTooLong | ReachRefused):
        return 422
    if isinstance(exc, GuardrailBlockedError):
        return 422
    if isinstance(exc, PermissionError):
        return 403
    if isinstance(exc, AgentClientNotRunning):
        # Core has only just started: the agent's host sends the post again,
        # as for any 503, rather than taking it as refused.
        return 503
    if isinstance(exc, MembershipFixed):
        # As the room routes answer it: nothing is wrong with the request, the
        # room is a direct or group conversation.
        return 409
    if isinstance(exc, ValueError):
        # Operations raise ValueError for "you asked for something that is not
        # there or not allowed yet" - surfaced rather than swallowed.
        return 400
    if isinstance(exc, BridgeOperationError):
        # A messaging platform refused what the operation asked of it, and
        # its reason names what to change.
        return 502
    return None


def list_operations() -> dict[str, dict[str, Any]]:
    """Every operation, with its parameters.

    Read straight off the registry both doors are built from, so this is the
    authoritative list — for clients and for the protocol documentation.
    """
    return {
        op.name: {
            "description": op.description,
            "input_schema": op.input_schema,
        }
        for op in all_operations().values()
    }


async def call_operation(
    *,
    operation: str,
    arguments: dict[str, Any],
    agent_id: str,
    connection_id: str | None,
    session: CallerSession | None,
    client_txn_id: str | None = None,
    switch_url: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    tenant_id: str | None = None,
    active_room_id: str | None = None,
) -> Any:
    """Run one operation on behalf of an agent.

    `connection_id` becomes the caller's session key, so an operation that
    depends on the caller's room binding — `connect_to_room`, `post_message`,
    `assume_role` — resolves it from the connection rather than from an MCP
    transport session. That is what makes the two doors interchangeable.

    `session` is set when the caller named an SDK session, and is what those
    same operations prefer: it says which room *this* caller is in, where the
    connection can only say which rooms it covers between them.
    """
    op = get_operation(operation)
    if op is None:
        raise UnknownOperationError(operation, list(all_operations()))

    fn = op.fn
    signature = inspect.signature(fn)
    accepted = set(signature.parameters)

    unexpected = set(arguments) - accepted
    if unexpected:
        raise BadArgumentsError(
            f"{operation} does not accept: {', '.join(sorted(unexpected))}"
        )

    call_args: dict[str, Any] = dict(arguments)

    missing = [
        name
        for name, param in signature.parameters.items()
        if name not in call_args and param.default is inspect.Parameter.empty
    ]
    if missing:
        raise BadArgumentsError(f"{operation} requires: {', '.join(missing)}")

    sandbox_scope = None
    if session_factory is not None and tenant_id is not None:
        effective_room_id = active_room_id or (
            session.room_id if session is not None else None
        )
        target_room_arg = call_args.get("room_id")
        sandbox_scope = await resolve_agent_sandbox_scope(
            session_factory=session_factory,
            tenant_id=tenant_id,
            agent_id=agent_id,
            active_room_id=effective_room_id,
            target_room_id=target_room_arg
            if isinstance(target_room_arg, str)
            else None,
        )
        if sandbox_scope is not None:
            await enforce_sandbox_before_operation(
                session_factory=session_factory,
                tenant_id=tenant_id,
                scope=sandbox_scope,
                operation=operation,
                arguments=call_args,
            )

    # The agent bridge's side of `switch.bridge.*`: every operation an agent
    # calls is an event in, timed as a call, and counted as an error when it
    # raises. `event` is the operation's name, bounded by the registry.
    metrics().increment(
        BRIDGE_EVENTS_IN, {"bridge": "agent", "platform": "switch", "event": operation}
    )
    started = time.perf_counter()
    with call_context(
        CallContext(
            agent_id=agent_id,
            session_key=connection_id,
            session=session,
            client_txn_id=client_txn_id,
            switch_url=switch_url,
        )
    ):
        try:
            result = fn(**call_args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            metrics().increment(
                BRIDGE_ERRORS,
                {
                    "bridge": "agent",
                    "platform": "switch",
                    "bridge_name": "switch",
                    "direction": "inbound",
                    "kind": classify_bridge_error(exc, None),
                },
            )
            raise
    metrics().observe(
        BRIDGE_CALL_DURATION,
        {"bridge": "agent", "platform": "switch", "kind": operation},
        (time.perf_counter() - started) * 1000.0,
    )
    if sandbox_scope is not None:
        result = filter_sandbox_result(
            scope=sandbox_scope, operation=operation, result=result
        )
    return result


# ── HTTP router ──────────────────────────────────────────────────────────────


# The only keys an agent's host may put on a room post, and how long one
# may be: they share Core's per-sender key with the restart line
# (`restart:<turnId>`), which a host must never be able to claim.
REPLY_KEY_PREFIX = "reply:"
MAX_REPLY_KEY_LENGTH = 200
# Plain characters only: the key goes into the sender's key column
# and logs. A host's keys are `reply:<uuid>` and `reply:<uuid>:lost`.
REPLY_KEY_PATTERN = re.compile(r"reply:[A-Za-z0-9:_-]+")


def checked_reply_key(value: str | None) -> str | None:
    """The `X-Switch-Client-Txn-Id` a call carries, refused unless it is a
    reply key of at most `MAX_REPLY_KEY_LENGTH` characters."""
    if value is None:
        return None
    if len(value) > MAX_REPLY_KEY_LENGTH or not REPLY_KEY_PATTERN.fullmatch(value):
        raise HTTPException(
            status_code=400,
            detail=(
                f"X-Switch-Client-Txn-Id must be {REPLY_KEY_PREFIX!r} followed by "
                "letters, digits, ':', '_' or '-', at most "
                f"{MAX_REPLY_KEY_LENGTH} characters"
            ),
        )
    return value


def reply_key(value: str | None) -> str | None:
    """The host's reply key for this call's room post."""
    return checked_reply_key(value)


SESSION_SELECTOR_HEADERS = (
    "X-Switch-Session-Id",
    "X-Switch-Session-Host-Id",
    "X-Switch-Session-Epoch",
)


async def resolve_caller(
    *,
    agent_id: str,
    protocol: AgentCore,
    factory: async_sessionmaker[AsyncSession],
    connection_id: str | None,
    session_id: str | None,
    host_id: str | None,
    epoch: str | None,
) -> tuple[str | None, CallerSession | None]:
    """Who is calling and what they are bound to, from the selector they sent.

    A connection selector names the connection. A session selector adds which
    of the agent's sessions on it is calling, and so which room that session
    connected to — the fact a connection shared by several sessions cannot
    supply. The connection is never taken on trust: one belonging to another
    agent, or one that has died, is refused.
    """
    bound = connection_id
    if session_id is not None and connection_id is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "a session selector names the connection it calls over; "
                "send X-Switch-Connection-Id with X-Switch-Session-Id"
            ),
        )
    if session_id is not None and len(session_id) > MAX_ID_LENGTH:
        # The session is recorded with the room it connects to, and its id
        # travels in the signals that tell other processes it lost the room.
        raise HTTPException(
            status_code=400,
            detail=f"X-Switch-Session-Id must be at most {MAX_ID_LENGTH} characters",
        )
    if bound is None:
        return None, None

    # The connection may be held by another process, and its row written a
    # moment before this request; and the rooms it claimed, or the calling
    # session's room, may have moved through another process whose answer the
    # caller already has. So the rows are read again before the caller is
    # resolved, rather than this process's copy trusted: a copy only a moment
    # old would refuse the caller, or post into the room it left.
    await protocol.connections.refresh(agent_id)

    caller: CallerSession | None = None
    if session_id is not None:
        # Host and epoch are the host's own business now: Switch keeps no
        # record of a session to check them against, only which room it
        # connected to.
        caller = CallerSession(
            id=session_id,
            host_id=host_id or "",
            epoch=epoch or "",
            room_id=protocol.connections.session_room(agent_id, session_id),
            placed_by_controller=False,
        )

    # Derived, never taken on trust: a connection belonging to another agent,
    # or to one that has already died, is refused rather than silently treated
    # as no connection at all.
    try:
        protocol.connections.require(agent_id, bound)
    except UnknownConnectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return bound, caller


async def resolve_controller_caller(
    *, agent_id: str, protocol: AgentCore, room_id: str | None
) -> tuple[str, CallerSession]:
    """The caller, for a controller acting as one of its agents.

    The controller keeps its agents' sessions to itself, so it names the room
    the calling session works in with `X-Switch-Room-Id`, and that room stands
    where a session selector's would. Membership is checked here; without the
    header an operation that needs a room fails as for any caller in none.

    The caller is the agent's holder id (`ControllerPresence.holder_id`), as
    both session key and session: it is what a role lease is held under and
    what reads the agent's unread counts, for every session the controller
    runs. Connection and session selector headers mean nothing to Switch here
    — they name the controller's local relay — and are not read.
    """
    holder = protocol.connections.controllers.holder_of(agent_id)
    if holder is None:
        raise HTTPException(
            status_code=403,
            detail=f"agent {agent_id} is no longer run by this controller",
        )
    if room_id is not None:
        try:
            await protocol.require_room_member(agent_id, room_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    return holder, CallerSession(
        id=holder, host_id="", epoch="", room_id=room_id, placed_by_controller=True
    )


async def media_cross_room_content(
    *,
    request: Request,
    agent_id: str,
    room_id: str,
    protocol: AgentCore,
    connection_id: str | None,
    session_id: str | None,
    host_id: str | None,
    epoch: str | None,
    caller_room_id: str | None,
) -> dict[str, object] | None:
    """Resolve the calling session on `/media` the same way `post_operation`
    does, and return the cross-room marker when the upload is from outside
    `room_id`. A stale or dead connection header must not refuse the upload:
    if resolving the caller fails, post anyway without the marker."""
    is_controller = isinstance(request.scope.get("controller"), ControllerPrincipal)
    session_key: str | None
    caller: CallerSession | None
    if is_controller:
        if caller_room_id is None:
            # Controller agent on an older host with sessions in several rooms
            # (unknown origin): don't mark every upload as cross-room.
            return None
        try:
            session_key, caller = await resolve_controller_caller(
                agent_id=agent_id, protocol=protocol, room_id=caller_room_id
            )
        except HTTPException:
            return None
    elif connection_id is not None or session_id is not None:
        try:
            session_key, caller = await resolve_caller(
                agent_id=agent_id,
                protocol=protocol,
                factory=protocol.session_factory,
                connection_id=connection_id,
                session_id=session_id,
                host_id=host_id,
                epoch=epoch,
            )
        except HTTPException:
            return None
    else:
        # No caller headers (direct REST or older Console): mark cross-room
        # only when the agent has no live connection/session in this room.
        await protocol.connections.refresh(agent_id)
        if protocol.connections.live_in_room(agent_id, room_id):
            return None
        return cross_room_post_content(None)

    with call_context(
        CallContext(agent_id=agent_id, session_key=session_key, session=caller)
    ):
        connected = await bound_rooms(protocol)
    target = classify_posting_room(room_id, connected)
    return cross_room_post_content(target.origin_room_id) if target.cross_room else None


router = APIRouter(prefix="/agents", tags=["operations"])


@router.get("/{agent_id}/ops")
async def get_operations(
    agent_id: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
) -> dict[str, Any]:
    """List every operation and its parameters, straight from the registry."""
    return {"operations": list_operations()}


@router.post("/{agent_id}/ops/{operation}")
async def post_operation(
    request: Request,
    agent_id: str,
    operation: str,
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    body: dict[str, Any] | None = None,
    connection_id: Annotated[str | None, Header(alias="x-switch-connection-id")] = None,
    session_id: Annotated[str | None, Header(alias="x-switch-session-id")] = None,
    host_id: Annotated[str | None, Header(alias="x-switch-session-host-id")] = None,
    epoch: Annotated[str | None, Header(alias="x-switch-session-epoch")] = None,
    room_id: Annotated[str | None, Header(alias="x-switch-room-id")] = None,
    client_txn_id: Annotated[str | None, Header(alias="x-switch-client-txn-id")] = None,
) -> dict[str, Any]:
    """Run one operation. The body is the operation's arguments.

    The caller says what it is bound to, and that is what an operation
    depending on the caller's room binding resolves it from. Either
    `X-Switch-Connection-Id`, naming an open connection, or the session
    selector — `X-Switch-Session-Id` with `X-Switch-Session-Host-Id` and
    `X-Switch-Session-Epoch` — naming the session that bound one. Both are
    read from headers rather than the body, and both are checked against the
    calling agent. Only the session selector resolves a room for a caller
    sharing its connection with other sessions.

    A controller acting as the agent sends `X-Switch-Room-Id` instead
    (`resolve_controller_caller`).

    `X-Switch-Client-Txn-Id`, when sent, is the host's key for the room post
    this call makes (`reply:…`): asked again under it, after an answer
    lost to a Switch restart, the post is the one already made (`reply_key`).
    """
    key = reply_key(client_txn_id)
    caller: CallerSession | None
    session_key: str | None
    if isinstance(request.scope.get("controller"), ControllerPrincipal):
        session_key, caller = await resolve_controller_caller(
            agent_id=agent.id, protocol=protocol, room_id=room_id
        )
    else:
        session_key, caller = await resolve_caller(
            agent_id=agent.id,
            protocol=protocol,
            factory=factory,
            connection_id=connection_id,
            session_id=session_id,
            host_id=host_id,
            epoch=epoch,
        )
        if room_id is not None:
            if (
                caller is not None
                and caller.room_id is not None
                and caller.room_id != room_id
            ):
                raise HTTPException(
                    status_code=403,
                    detail="X-Switch-Room-Id does not match the calling session's room.",
                )
            try:
                await protocol.require_room_member(agent.id, room_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc

    effective_room_id = (
        caller.room_id if caller is not None and caller.room_id is not None else room_id
    )
    try:
        result = await call_operation(
            operation=operation,
            arguments=body or {},
            agent_id=agent.id,
            connection_id=session_key,
            session=caller,
            client_txn_id=key,
            switch_url=switch_url_of(request.url.scheme, request.url.netloc),
            session_factory=factory,
            tenant_id=getattr(agent, "tenant_id", None) or current_tenant_id(),
            active_room_id=effective_room_id,
        )
    except Exception as exc:
        status = refusal_status(exc)
        if status is None:
            raise
        raise HTTPException(status_code=status, detail=str(exc)) from exc

    return {"result": result}

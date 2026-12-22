"""Who is calling an operation, and what they are bound to.

Operations take their arguments and nothing else. Everything about the caller —
which agent, which connection or session, and therefore which room — is
resolved here, so an operation's signature carries no transport types and the
same function serves both front doors.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from switch_core.bridges.agent.operations.callctx import (
    CallerSession,
    current_call_context,
)
from switch_core.bridges.agent.protocol.event_buffer import Reader

if TYPE_CHECKING:
    from switch_core.bridges.agent.protocol.agent_core import AgentCore

logger = logging.getLogger(__name__)

_protocol: AgentCore | None = None


def init_operations_protocol(protocol: AgentCore) -> None:
    global _protocol
    _protocol = protocol


def get_protocol() -> AgentCore:
    assert _protocol is not None, "operations protocol not initialized"
    return _protocol


def get_agent_id() -> str:
    """The agent this call is being made on behalf of.

    Every front door binds a call context before dispatching, so operations
    never reach into a transport to find out who is calling.
    """
    bound = current_call_context()
    if bound is None:
        raise ValueError(
            "No call context bound — the front door must establish the caller "
            "before dispatching an operation"
        )
    return bound.agent_id


def session_key() -> str | None:
    """The thing that owns this caller's room binding.

    A connection id, or an MCP transport session — operations only ever compare
    it for equality, so which one it is does not matter above this line. None
    when the caller is bound to nothing, which the operations that need a room
    report as "not connected".
    """
    bound = current_call_context()
    return bound.session_key if bound is not None else None


def client_txn_id() -> str | None:
    """The key the caller's host put on this call's room post, if any."""
    bound = current_call_context()
    return bound.client_txn_id if bound is not None else None


def caller_switch_url() -> str:
    """The address this call reached Switch at (`CallContext.switch_url`)."""
    bound = current_call_context()
    if bound is None or bound.switch_url is None:
        raise ValueError("Switch could not tell which address this call reached it at.")
    return bound.switch_url


def caller_session() -> CallerSession | None:
    """The SDK session this call was made by, when the caller named one.

    None for a caller that identified itself with a bare connection or an MCP
    transport session — which is most of them, and stays supported.
    """
    bound = current_call_context()
    return bound.session if bound is not None else None


def counting_reader() -> Reader | None:
    """Who a room's unread count belongs to while this caller is in it.

    The session when the caller named one. A controller connection carries
    every session of an agent, so asking which of them read a room would get
    the same answer for all of them, and one session's reading would clear a
    count another was owed. Otherwise the connection or transport session,
    which for a caller with no session of its own is the only identity there
    is — and the one thing in the room.
    """
    caller = caller_session()
    if caller is not None:
        return Reader(id=caller.id, is_session=True)
    key = session_key()
    return Reader(id=key, is_session=False) if key is not None else None


async def bound_rooms(protocol: AgentCore | None = None) -> set[str]:
    """The rooms this caller is bound to, empty when it is bound to none.

    A caller that named its session is answered from that session's own
    binding, and only from it. This is the one place the distinction has to be
    made: a controller connection carries the rooms of every session behind it,
    so asking the connection would hand this caller its siblings' rooms and
    turn a perfectly well-specified call into "several rooms, pick one".

    Otherwise the live connection is asked, then the table. A connection that
    has claimed a room is in it whether or not anything was ever written down;
    the table is consulted only for callers that predate connections (an MCP
    transport session), and goes away with them.
    """
    caller = caller_session()
    if caller is not None:
        return {caller.room_id} if caller.room_id is not None else set()

    key = session_key()
    if not key:
        return set()

    proto = protocol if protocol is not None else get_protocol()
    connection = proto.connections.get(key)
    if connection is not None and connection.rooms:
        return set(connection.rooms)

    async with proto.session_factory() as db:
        result = await proto.agent_session_store.get_connected_room(db, key)
    if result is None:
        return set()
    _, room_id = result
    return {room_id}


async def require_connected_room() -> str:
    """The room this caller is bound to, or a clear error saying it is not."""
    return sole_connected_room(await bound_rooms())


def sole_connected_room(rooms: set[str]) -> str:
    """The one room in `rooms`, or a clear error saying why there is not one.

    Split from `require_connected_room` for callers that need the whole bound
    set as well and must not pay for reading it twice.
    """
    if not rooms:
        caller = caller_session()
        if caller is not None and caller.placed_by_controller:
            raise ValueError(
                "Not connected to a room: the agent controller running this agent "
                "named no room for this session, so it has no record of the "
                "session connecting to one. Call connect_to_room again; if this "
                "keeps happening, the agent controller's log says why."
            )
        raise ValueError("Not connected to a room. Call connect_to_room first.")
    if len(rooms) > 1:
        raise ValueError(
            "This connection covers several rooms; the operation needs one "
            "— pass the room explicitly or use a single-room connection."
        )
    return next(iter(rooms))


@dataclass(frozen=True)
class PostingRoom:
    """Where a post is going, and whether the caller is posting from outside it."""

    room_id: str
    origin_room_id: str | None
    cross_room: bool


def classify_posting_room(target_room_id: str, connected: set[str]) -> PostingRoom:
    """Whether posting to `target_room_id` is from outside `connected`."""
    if target_room_id in connected:
        return PostingRoom(
            room_id=target_room_id, origin_room_id=None, cross_room=False
        )
    origin = next(iter(connected)) if len(connected) == 1 else None
    return PostingRoom(room_id=target_room_id, origin_room_id=origin, cross_room=True)


async def posting_room(room_id: str | None) -> PostingRoom:
    """The room a post goes to: `room_id` when the caller named one it is a
    member of, else the room it is connected to.

    Naming a room lets a session post somewhere else without moving there:
    connecting to post would take that room from the session attending it,
    and leave this one away from its own room until it came back.
    """
    if room_id is None:
        return PostingRoom(
            room_id=await require_connected_room(),
            origin_room_id=None,
            cross_room=False,
        )
    await get_protocol().require_room_member(get_agent_id(), room_id)
    return classify_posting_room(room_id, await bound_rooms())


async def connected_room() -> str | None:
    """The room this caller is bound to, or None when there is not exactly one.

    The non-raising counterpart of `require_connected_room`, for operations
    that work without a room but say something extra when there is one.
    """
    rooms = await bound_rooms()
    return next(iter(rooms)) if len(rooms) == 1 else None

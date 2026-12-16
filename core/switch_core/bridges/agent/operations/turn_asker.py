"""Who asked an agent to make an owner-only tool call.

Shared by `invite_to_workspace` and the agent skill tools (`list_skills`,
`save_skill`, `attach_skill`, `detach_skill`). Every message the agent's turns
under way answer (`session_activity_items`; the calling session's, or every one
in the calling room for an agent its controller runs) must be the owner's own.
When that can't be told (no session or room named, no turn reported yet, or one
no message started), the caller falls back to the narrower rule: allow only an
agent nobody other than its owner and their agents can address, where none of
those agents takes requests from anyone else either.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.addressing import parse_policy
from switch_core.agent_exposure import others_can_address
from switch_core.bridges.agent.operations.context import caller_session
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    Message,
    require_tenant_id,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.addressing import AddressingResolver

#: A turn still under way: the one a tool call is made from.
_TURN_UNDER_WAY = ("queued", "running")
#: A turn its host left under way this long unchanged is not one a call is
#: made from: the host died mid-turn.
TURN_STALE = timedelta(minutes=30)


async def current_turn_keys(session: AsyncSession, agent: Agent) -> list[str]:
    """Stable identifiers (`session_id:turn_id`) for the turns currently under
    way in this call's scope, or an empty list when no tracked turn is active."""
    caller = caller_session()
    if caller is None:
        return []
    rows = AgentSessionActivityItem
    tenant_id = require_tenant_id()
    if caller.placed_by_controller:
        if caller.room_id is None:
            return []
        scope = rows.room_id == caller.room_id
    else:
        scope = rows.session_id == caller.id
    stale_cutoff = func.now() - TURN_STALE
    turns = (
        await session.execute(
            select(rows.session_id, rows.turn_id).where(
                rows.tenant_id == tenant_id,
                rows.agent_id == agent.id,
                rows.kind == "turn",
                rows.status.in_(_TURN_UNDER_WAY),
                rows.updated_at > stale_cutoff,
                scope,
            )
        )
    ).all()
    return sorted({f"{session_id}:{turn_id}" for session_id, turn_id in turns})


async def turn_asker(session: AsyncSession, agent: Agent, owner_id: str) -> str:
    """Who asked for this call, from the agent's turns under way that it can
    come from: the calling session's, or, for an agent its controller runs
    (which keeps its sessions to itself), every one in the room the call
    names. "owner" when every message those turns answer (the ones that
    started them, and any sent into them since) is the owner's own, "someone
    else" when any is not, "unknown" when that can't be told: no session or
    room named, no turn reported for it yet, or one no message started.

    If any under-way turn in scope has been unchanged for `TURN_STALE` (a
    long-running turn whose own row has not moved, or a host that died
    mid-turn before `session_activity`'s orphan sweep ended it), this returns
    "stale" (treated as unknown/fail-closed by callers, with wording tailored
    to a turn still in progress) rather than dropping that turn and judging by
    the remaining turns alone."""
    caller = caller_session()
    if caller is None:
        return "unknown"
    rows = AgentSessionActivityItem
    tenant_id = require_tenant_id()
    if caller.placed_by_controller:
        if caller.room_id is None:
            return "unknown"
        scope = rows.room_id == caller.room_id
    else:
        scope = rows.session_id == caller.id
    stale_cutoff = func.now() - TURN_STALE
    turns = (
        await session.execute(
            select(
                rows.session_id,
                rows.turn_id,
                rows.updated_at <= stale_cutoff,
            ).where(
                rows.tenant_id == tenant_id,
                rows.agent_id == agent.id,
                rows.kind == "turn",
                rows.status.in_(_TURN_UNDER_WAY),
                scope,
            )
        )
    ).all()
    if not turns:
        return "unknown"
    if any(is_stale for _, _, is_stale in turns):
        return "stale"
    message_ids = set(
        await session.scalars(
            select(rows.message_id).where(
                rows.tenant_id == tenant_id,
                rows.agent_id == agent.id,
                tuple_(rows.session_id, rows.turn_id).in_(
                    [(session_id, turn_id) for session_id, turn_id, _ in turns]
                ),
                rows.kind.in_(("turn", "user-message")),
                rows.message_id.is_not(None),
            )
        )
    )
    if not message_ids:
        return "unknown"
    messages = (
        await session.execute(
            select(Message.sender_id, Message.content).where(
                Message.tenant_id == tenant_id,
                Message.transport_event_id.in_(message_ids),
            )
        )
    ).all()
    if len(messages) != len(message_ids):
        return "unknown"
    resolver = AddressingResolver(
        room_store=RoomStore(),
        room_role_store=RoomRoleStore(),
        client_store=ClientStore(),
        agent_store=AgentStore(),
        external_user_store=ExternalUserStore(),
        live_connection_ids=set,
    )
    for sender_id, content in messages:
        principal = await resolver.resolve_sender(session, sender_id, content)
        if principal is None:
            return "someone else"
        if principal.kind == "platform":
            if principal.on_behalf_of != owner_id:
                return "someone else"
        elif principal.kind == "agent" or principal.user_ids != [owner_id]:
            return "someone else"
    return "owner"


async def open_agent_it_answers(
    agent_store: Any,
    session: AsyncSession,
    agent: Agent,
    owner_id: str | None = None,
) -> str | None:
    """The name of one of the owner's other agents that people other than
    the owner may address, when `agent` takes requests from the owner's
    agents: a way for anyone who can message that one to have `agent` act
    with its owner's rights. None when there is no such way."""
    policy = parse_policy(agent.addressing_policy)
    admits_agents = any(rule.owner_agents or rule.agents != [] for rule in policy.rules)
    effective_owner_id = owner_id if owner_id is not None else agent.owner_id
    if not admits_agents or effective_owner_id is None:
        return None
    for other in await agent_store.get_by_owner(session, effective_owner_id):
        if other.id != agent.id and await others_can_address(session, other):
            return str(other.name)
    return None

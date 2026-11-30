"""A room's routing mode and triage agent, one implementation for the room
detail, `PUT /rooms/{id}/routing`, `PUT /rooms/{id}/auto-route`, `!routing`
and the commands it replaced.

The mode is resolved from the room's own choice, its workspace's default and
the server's (`decision/routing.py`); the triage agent is
`auto_route_fallback_agent` (an agent id). Whether auto-route can act in the
room is the workspace's (`decision/settings.py`), and the operator's: while
the kill switch is off (`switch-auto-route off`), every Auto-route room says it
acts as Follow-ups, with the operator's reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from switch_core.db.models import Agent, Room, room_agents
from switch_core.db.stores.room_store import RoomStore, auto_route_fallback_in
from switch_core.db.stores.server_settings_store import ServerSettingsStore
from switch_core.decision.routing import (
    MODE_LABELS,
    ResolvedRouting,
    RoomRouting,
    RoutingMode,
    resolve_routing,
)
from switch_core.decision.settings import (
    FLAG_OFF_REASON,
    Availability,
    DecisionAvailability,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


KILLSWITCH_REASON = (
    "Whoever runs Switch has turned auto-route off for the whole server for now. "
    "The room's setting is kept and takes effect again when they turn it back on."
)


@dataclass(frozen=True)
class RoomRoutingState:
    """The room's resolved routing, with names for display: `agent_name` is
    the One agent's; `fallback_agent` the triage agent's id, and
    `fallback_agent_name` its name. `auto_route_available` is whether
    auto-route can act in the room, and `auto_route_reason` why not; an
    Auto-route room acts as Follow-ups while it cannot."""

    routing: ResolvedRouting
    agent_name: str | None
    fallback_agent: str | None
    fallback_agent_name: str | None
    auto_route_available: bool
    auto_route_reason: str | None
    # The workspace's own default, None while it follows the server's.
    workspace_default: RoutingMode | None
    server_default: RoutingMode

    @property
    def mode(self) -> RoutingMode:
        return self.routing.mode

    @property
    def acting_as(self) -> RoutingMode:
        """The mode the room acts as: Follow-ups for an Auto-route room where
        auto-route cannot act."""
        if self.mode is RoutingMode.AUTO_ROUTE and not self.auto_route_available:
            return RoutingMode.FOLLOW_UPS
        return self.mode


@dataclass(frozen=True)
class AutoRouteState:
    """The room's routing as the older auto-route view has it: `on` while
    its mode is Auto-route; `available` whether auto-route can act in the
    room, and `reason` why not; `fallback_agent` the triage agent's id, and
    `fallback_agent_name` its name; `assigned_agent` the One agent."""

    on: bool
    available: bool
    reason: str | None
    fallback_agent: str | None
    fallback_agent_name: str | None
    assigned_agent: str | None
    assigned_agent_name: str | None


class AutoRouteRefused(ValueError):
    """A change to the room's routing that cannot be made; the message says
    why, for the person who asked."""


def describe_mode(mode: RoutingMode, agent_name: str | None) -> str:
    """The mode as people are told it: "One agent (helper)" names the agent."""
    label = MODE_LABELS[mode]
    if mode is RoutingMode.ONE_AGENT:
        return f"{label} ({agent_name or 'an agent no longer here'})"
    return label


async def room_routing_state(
    session: AsyncSession, availability: DecisionAvailability, room: Room
) -> RoomRoutingState:
    workspace_default = await availability.store.default_routing(
        session, room.tenant_id
    )
    routing = resolve_routing(
        room.metadata_, workspace_default, availability.default_routing
    )
    agent = (
        await session.get(Agent, routing.agent_id)
        if routing.agent_id is not None
        else None
    )
    fallback_id = auto_route_fallback_in(room.metadata_)
    fallback = await session.get(Agent, fallback_id) if fallback_id else None
    checked = (
        await availability.check(session, room.tenant_id)
        if availability.enabled
        else Availability(available=False, reason=FLAG_OFF_REASON)
    )
    if checked.available:
        switch = await ServerSettingsStore().auto_route(session)
        if switch.disabled:
            checked = Availability(
                available=False,
                reason=KILLSWITCH_REASON
                + (f" Their reason: {switch.reason}" if switch.reason else ""),
            )
    return RoomRoutingState(
        routing=routing,
        agent_name=agent.name if agent is not None else None,
        fallback_agent=fallback_id,
        fallback_agent_name=fallback.name if fallback is not None else None,
        auto_route_available=checked.available,
        auto_route_reason=checked.reason,
        workspace_default=workspace_default,
        server_default=availability.default_routing,
    )


async def auto_route_state(
    session: AsyncSession, availability: DecisionAvailability, room: Room
) -> AutoRouteState:
    return auto_route_from(await room_routing_state(session, availability, room))


def auto_route_from(state: RoomRoutingState) -> AutoRouteState:
    one_agent = state.mode is RoutingMode.ONE_AGENT
    return AutoRouteState(
        on=state.mode is RoutingMode.AUTO_ROUTE,
        available=state.auto_route_available,
        reason=state.auto_route_reason,
        fallback_agent=state.fallback_agent,
        fallback_agent_name=state.fallback_agent_name,
        assigned_agent=state.routing.agent_id if one_agent else None,
        assigned_agent_name=state.agent_name if one_agent else None,
    )


async def set_room_routing(
    session: AsyncSession,
    availability: DecisionAvailability,
    room_store: RoomStore,
    room: Room,
    mode: RoutingMode | None,
    agent: Agent | None,
) -> None:
    """Set the room's own routing mode, or with `mode` None return it to the
    workspace's default. Auto-route is refused where it cannot act, so nobody
    is told it is working when it is not; One agent needs `agent`, in the
    room, and no other mode takes one."""
    if (mode is RoutingMode.ONE_AGENT) != (agent is not None):
        raise AutoRouteRefused(
            "One agent needs the agent to send every message to."
            if agent is None
            else "Only One agent names an agent."
        )
    if mode is RoutingMode.AUTO_ROUTE:
        checked = await availability.check(session, room.tenant_id)
        if not checked.available:
            raise AutoRouteRefused(checked.reason or "Auto-route is unavailable here.")
    if agent is not None:
        member = await session.scalar(
            select(room_agents.c.agent_id).where(
                room_agents.c.room_id == room.id, room_agents.c.agent_id == agent.id
            )
        )
        if member is None:
            raise AutoRouteRefused(f"{agent.name} is not in this room.")
    choice = (
        None
        if mode is None
        else RoomRouting(mode, agent.id if agent is not None else None)
    )
    await room_store.set_routing(session, room.id, choice)


async def set_auto_route_on(
    session: AsyncSession,
    availability: DecisionAvailability,
    room_store: RoomStore,
    room: Room,
    on: bool,
) -> None:
    """The older on/off switch, as a mode: on is Auto-route, refused where it
    cannot act; off is Follow-ups."""
    await set_room_routing(
        session,
        availability,
        room_store,
        room,
        RoutingMode.AUTO_ROUTE if on else RoutingMode.FOLLOW_UPS,
        None,
    )


async def room_agent(session: AsyncSession, room_id: str, handle: str) -> Agent | None:
    """The agent in the room going by `handle`, ignoring case: its id, its
    name or its alias here, with or without a leading `@`."""
    handle = handle.removeprefix("@").lower()
    result = await session.execute(
        select(Agent)
        .join(room_agents, room_agents.c.agent_id == Agent.id)
        .where(
            room_agents.c.room_id == room_id,
            (func.lower(Agent.id) == handle)
            | (func.lower(Agent.name) == handle)
            | (func.lower(room_agents.c.alias) == handle),
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def set_auto_route_fallback(
    session: AsyncSession, room_store: RoomStore, room: Room, agent: Agent | None
) -> None:
    """Name the room's triage agent, or none. It must be in the room, and it
    cannot be the room's One agent, which already gets every untagged
    message."""
    if agent is not None:
        member = await session.scalar(
            select(room_agents.c.agent_id).where(
                room_agents.c.room_id == room.id, room_agents.c.agent_id == agent.id
            )
        )
        if member is None:
            raise AutoRouteRefused(f"{agent.name} is not in this room.")
        own = await room_store.routing_choice(session, room.id)
        if own is not None and own.agent_id == agent.id:
            raise AutoRouteRefused(
                f"{agent.name} is this room's one agent, so it already gets "
                "every message that tags nobody; a triage agent has to be "
                "another agent."
            )
    await room_store.set_auto_route_fallback(
        session, room.id, agent.id if agent is not None else None
    )

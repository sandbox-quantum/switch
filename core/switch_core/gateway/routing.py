"""A room's routing mode, and a workspace's default for its rooms
(`decision/routing.py`): the API behind the routing control in Switch Console
and the dashboard, the same settings as `!routing`.

- `GET /rooms/{id}/routing` for anyone who can see the room, and
  `PUT /rooms/{id}/routing` for the room's owner, its room admins and
  workspace admins (`room_policy`'s "configure"), as `PUT /rooms/{id}/auto-route`.
- `GET/PUT /decision-settings/default-routing` for workspace admins.

Mounted with the `follow_the_conversation` flag (`gateway/app.py`), without
which no routing mode acts.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.authz import Principal
from switch_core.config import SwitchConfig
from switch_core.db.models import Agent, User, require_tenant_id
from switch_core.db.stores.room_store import RoomStore
from switch_core.decision.room import (
    AutoRouteRefused,
    RoomRoutingState,
    room_agent,
    room_routing_state,
    set_room_routing,
)
from switch_core.decision.routing import RoutingMode
from switch_core.decision.settings import DecisionAvailability
from switch_core.gateway.auth import (
    authorize_room,
    get_current_user,
    get_tenant_is_admin,
    require_tenant_admin,
)
from switch_core.gateway.dependencies import get_config, get_room_store, get_session
from switch_core.gateway.schemas import (
    DefaultRoutingRequest,
    DefaultRoutingResponse,
    RoomRoutingDetail,
    RoomRoutingRequest,
    RoutingAgentRef,
)

router = APIRouter()


def get_decision_availability(
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> DecisionAvailability:
    """Whether auto-route can act in a room, and the server's default routing
    mode: the server's flag and defaults, and the room's workspace's choice
    (`decision/settings.py`)."""
    return DecisionAvailability.from_config(config)


def routing_detail(state: RoomRoutingState) -> RoomRoutingDetail:
    routing = state.routing
    default = state.workspace_default or state.server_default
    return RoomRoutingDetail(
        mode=routing.mode.value,  # type: ignore[arg-type]
        agent=(
            RoutingAgentRef(id=routing.agent_id, name=state.agent_name)
            if routing.agent_id is not None
            else None
        ),
        source=routing.source,
        fallback_agent=(
            RoutingAgentRef(id=state.fallback_agent, name=state.fallback_agent_name)
            if state.fallback_agent is not None
            else None
        ),
        default_mode=default.value,  # type: ignore[arg-type]
        default_source=(
            "workspace_default"
            if state.workspace_default is not None
            else "server_default"
        ),
        available=state.auto_route_available,
        reason=state.auto_route_reason,
    )


def _refused(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


@router.get("/rooms/{room_id}/routing")
async def get_room_routing(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomRoutingDetail:
    """The room's routing mode, where it comes from, and what it would be
    without the room's own choice."""
    room = await authorize_room(
        session, room_store, room_id, Principal(user.id, is_admin), "read"
    )
    return routing_detail(await room_routing_state(session, decisions, room))


@router.put("/rooms/{room_id}/routing")
async def put_room_routing(
    room_id: str,
    req: RoomRoutingRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomRoutingDetail:
    """Set the room's routing mode, or with `default` return it to the
    workspace's default. A refusal's detail is `{code, message}`: 409
    `auto_route_unavailable` for Auto-route where it cannot act; 422
    `agent_required`, `agent_not_for_mode` or `agent_not_in_room` for the
    One agent."""
    room = await authorize_room(
        session, room_store, room_id, Principal(user.id, is_admin), "configure"
    )
    if req.mode == "one_agent" and req.agent is None:
        raise _refused(
            422, "agent_required", "One agent needs the agent to send every message to."
        )
    if req.mode != "one_agent" and req.agent is not None:
        raise _refused(422, "agent_not_for_mode", "Only one_agent names an agent.")
    agent: Agent | None = None
    if req.agent is not None:
        agent = await room_agent(session, room.id, req.agent)
        if agent is None:
            raise _refused(
                422, "agent_not_in_room", f"No agent {req.agent!r} in this room."
            )
    mode = None if req.mode == "default" else RoutingMode(req.mode)
    try:
        await set_room_routing(session, decisions, room_store, room, mode, agent)
    except AutoRouteRefused as refused:
        if mode is RoutingMode.AUTO_ROUTE:
            raise _refused(409, "auto_route_unavailable", str(refused)) from refused
        raise _refused(422, "routing_refused", str(refused)) from refused
    await session.commit()
    await session.refresh(room)
    return routing_detail(await room_routing_state(session, decisions, room))


def _default_response(
    mode: RoutingMode | None, decisions: DecisionAvailability
) -> DefaultRoutingResponse:
    return DefaultRoutingResponse(
        mode=None if mode is None else mode.value,  # type: ignore[arg-type]
        server_default=decisions.default_routing.value,  # type: ignore[arg-type]
    )


@router.get("/decision-settings/default-routing")
async def get_default_routing(
    session: Annotated[AsyncSession, Depends(get_session)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    _admin: Annotated[User, Depends(require_tenant_admin)],
) -> DefaultRoutingResponse:
    """The workspace's default routing mode, null while it follows the
    server's."""
    mode = await decisions.store.default_routing(session, require_tenant_id())
    return _default_response(mode, decisions)


@router.put("/decision-settings/default-routing")
async def put_default_routing(
    req: DefaultRoutingRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    _admin: Annotated[User, Depends(require_tenant_admin)],
) -> DefaultRoutingResponse:
    """Set the workspace's default routing mode, which every room that has
    not chosen its own follows at once; null follows the server's. Auto-route
    where it cannot act is refused with 409 and the reason."""
    tenant_id = require_tenant_id()
    mode = None if req.mode is None else RoutingMode(req.mode)
    if mode is RoutingMode.AUTO_ROUTE:
        checked = await decisions.check(session, tenant_id)
        if not checked.available:
            raise _refused(
                409,
                "auto_route_unavailable",
                checked.reason or "Auto-route is unavailable here.",
            )
    await decisions.store.set_default_routing(session, tenant_id, mode)
    await session.commit()
    return _default_response(mode, decisions)

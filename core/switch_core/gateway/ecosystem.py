from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.config import SwitchConfig
from switch_core.db.models import User, require_tenant_id
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.user_store import UserStore
from switch_core.feature_flags import ECOSYSTEM_SHOW_OWNERS
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_bridge_store,
    get_config,
    get_session,
    get_user_store,
)
from switch_core.gateway.schemas import (
    EcosystemEdge,
    EcosystemGraphResponse,
    EcosystemNode,
)

router = APIRouter()

SWITCH_NODE_ID = "switch"


@router.get("/graph")
async def get_ecosystem_graph(
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> EcosystemGraphResponse:
    """Switch-centric ecosystem graph: the Switch at the centre, with agent
    types branching out (and individual agents under each type) and one branch
    per connected collaboration app.

    Whoever administers the workspace is shown every agent in it; a member
    only their own, as their Agents list and Home count them, and only the
    agent types they have one of. Messaging apps are the workspace's, and
    shown to everyone.

    The payload is a generic node/edge graph so it can be extended with more
    entity kinds later without changing its shape."""
    nodes: list[EcosystemNode] = [
        EcosystemNode(id=SWITCH_NODE_ID, kind="switch", label="Switch")
    ]
    edges: list[EcosystemEdge] = []

    # "Show owners" is gated by a deployment feature flag. When OFF the
    # graph withholds owner data entirely, so the frontend toggle is inert.
    show_owners = config.feature_flags[ECOSYSTEM_SHOW_OWNERS]

    # Agents grouped by connector_type -> one agent-type node per type, with
    # each agent hanging off its type.
    tenant_id = require_tenant_id()
    agents = [
        agent
        for agent in await agent_store.get_all(session)
        if agent.tenant_id == tenant_id and (is_admin or agent.owner_id == user.id)
    ]

    owner_names: dict[str, str] = {}
    if show_owners:
        owner_ids = {a.owner_id for a in agents if a.owner_id}
        for oid in owner_ids:
            owner = await user_store.get(session, oid)
            if owner:
                owner_names[oid] = owner.name

    by_type: dict[str, list] = {}
    for agent in agents:
        by_type.setdefault(agent.connector_type, []).append(agent)

    for connector_type, type_agents in by_type.items():
        type_node_id = f"type:{connector_type}"
        count = len(type_agents)
        nodes.append(
            EcosystemNode(
                id=type_node_id,
                kind="agent_type",
                label=connector_type,
                sublabel=f"{count} agent{'' if count == 1 else 's'}",
            )
        )
        edges.append(EcosystemEdge(source=SWITCH_NODE_ID, target=type_node_id))

        for agent in type_agents:
            agent_node_id = f"agent:{agent.id}"
            nodes.append(
                EcosystemNode(
                    id=agent_node_id,
                    kind="agent",
                    label=agent.name,
                    sublabel=agent.description or "",
                    owner_name=(
                        owner_names.get(agent.owner_id) if agent.owner_id else None
                    ),
                )
            )
            edges.append(EcosystemEdge(source=type_node_id, target=agent_node_id))

    # One branch per connected collaboration app.
    bridges = await bridge_store.get_listed(session)
    for bridge in bridges:
        bridge_node_id = f"bridge:{bridge.id}"
        nodes.append(
            EcosystemNode(
                id=bridge_node_id,
                kind="bridge",
                label=bridge.display_name,
                sublabel=f"{bridge.type} · {bridge.status}",
            )
        )
        edges.append(EcosystemEdge(source=SWITCH_NODE_ID, target=bridge_node_id))

    return EcosystemGraphResponse(nodes=nodes, edges=edges, show_owners=show_owners)

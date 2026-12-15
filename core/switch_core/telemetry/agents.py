"""Where an agent runs for Switch, for the agent events' `placement`."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, AgentController, AgentDefinition
from switch_core.db.session_scope import tenant_session

logger = logging.getLogger(__name__)


async def placement_of(session: AsyncSession, tenant_id: str, agent_id: str) -> str:
    """The kind of device Switch runs `agent_id` on (`agent_controllers.kind`),
    or `none` for an agent no device runs for Switch: one registered by hand,
    a subagent, or a managed agent not placed on a device."""
    kind = (
        await session.execute(
            select(AgentController.kind)
            .select_from(AgentDefinition)
            .join(
                AgentController,
                (AgentController.id == AgentDefinition.controller_id)
                & (AgentController.tenant_id == AgentDefinition.tenant_id),
            )
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
            )
        )
    ).scalar_one_or_none()
    return kind or "none"


async def describe_agent(
    session_factory: async_sessionmaker[AsyncSession], agent: Agent
) -> str:
    """`placement_of` on a session of its own, or `unknown` when it could not
    be read: an event about the agent goes out either way."""
    return await placement_by_id(session_factory, agent.tenant_id, agent.id)


async def placement_by_id(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, agent_id: str
) -> str:
    """`describe_agent`, for an agent known by its id."""
    try:
        async with tenant_session(session_factory, tenant_id) as session:
            return await placement_of(session, tenant_id, agent_id)
    except Exception:
        logger.warning(
            "Could not read where agent %s runs; its event says unknown.",
            agent_id,
            exc_info=True,
        )
        return "unknown"

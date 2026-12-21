"""A workspace with more clients than one statement takes parameters still starts.

Postgres refuses a statement with more than 32,767 bind parameters. As Core
starts it reads the agent behind every agent client of a workspace in one
query (`ClientLifecycleService._agents_by_client_id`), and that query matched
the clients with one parameter each. On staging the nightly load test had left
more clients than that in one workspace, so the read failed and Core did not
come up.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.stores.agent_store import AgentStore

from .test_agent_store import _make_agent

_MORE_THAN_A_STATEMENT_TAKES = 40_000


async def test_agents_are_read_for_any_number_of_ids(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        agent = await _make_agent(session, f"agent-{uuid.uuid4().hex[:8]}")
        await session.commit()
        agent_id, client_id = agent.id, agent.client_id
    assert client_id is not None
    missing = [f"missing-{n}" for n in range(_MORE_THAN_A_STATEMENT_TAKES)]

    store = AgentStore()
    async with session_factory() as session:
        by_client = await store.get_by_client_ids(session, [*missing, client_id])
        by_id = await store.get_many(session, [*missing, agent_id])
        children = await store.get_children(session, [*missing, agent_id])
        tools = await store.tool_counts(session, [*missing, agent_id])

    assert [found.id for found in by_client] == [agent_id]
    assert [found.id for found in by_id] == [agent_id]
    assert children == []
    assert tools == {}

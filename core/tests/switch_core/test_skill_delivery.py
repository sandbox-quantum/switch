"""The nudge a caller that does not commit itself leaves for its commit."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import skill_delivery
from switch_core.db.models import TENANT_ZERO_ID
from switch_core.skill_delivery import restart_agents_on_commit


class _Machines:
    def __init__(self) -> None:
        self.nudged: list[dict[str, int]] = []

    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]:
        # The real one raises revisions, so a transaction is open afterwards.
        await session.execute(text("SELECT 1"))
        return dict.fromkeys(agent_ids, 1)

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None:
        self.nudged.append(revisions)


async def test_machines_are_nudged_once_the_whole_transaction_commits_and_not_before(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    machines = _Machines()
    monkeypatch.setattr(skill_delivery, "_notifier", machines)
    async with session_factory() as session:
        await restart_agents_on_commit(session, TENANT_ZERO_ID, ["rolled-back"])
        await session.rollback()
        await session.execute(text("SELECT 1"))
        await session.commit()
        assert machines.nudged == []

        await restart_agents_on_commit(session, TENANT_ZERO_ID, ["a"])
        # A savepoint released later in the same transaction is not the commit.
        async with session.begin_nested():
            await restart_agents_on_commit(session, TENANT_ZERO_ID, ["b"])
        assert machines.nudged == []
        await session.commit()
        assert machines.nudged == [{"a": 1}, {"b": 1}]

        # Each is sent once.
        await session.execute(text("SELECT 1"))
        await session.commit()
        assert len(machines.nudged) == 2

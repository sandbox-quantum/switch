"""Agent names are a global namespace: registering a name that is taken is
refused, whoever asks, and leaves the agent that has it as it was."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_core import AgentExistsError
from switch_core.db.models import User
from tests.switch_core.bridges.agent.protocol.registration_harness import (
    make_service,
    register,
)


async def _make_user(
    session_factory: async_sessionmaker[AsyncSession], name: str, email: str
) -> str:
    async with session_factory() as session:
        user = User(name=name, email=email, role="user", password_hash="x")
        session.add(user)
        await session.commit()
        return user.id


class TestATakenName:
    async def test_another_owner_cannot_take_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc = make_service(session_factory)
        victim = await _make_user(session_factory, "victim", "victim@test")
        attacker = await _make_user(session_factory, "attacker", "attacker@test")

        agent_id = await register(svc, "acme-bot", victim)

        with pytest.raises(AgentExistsError):
            await register(svc, "acme-bot", attacker)

        async with session_factory() as session:
            agent = await svc.agent_store.get(session, agent_id)
            assert agent is not None
            assert agent.owner_id == victim

    async def test_its_own_owner_cannot_register_it_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc = make_service(session_factory)
        owner = await _make_user(session_factory, "owner", "owner@test")

        agent_id = await register(svc, "acme-bot", owner, description="first")

        with pytest.raises(AgentExistsError):
            await register(svc, "acme-bot", owner, description="second")

        async with session_factory() as session:
            agent = await svc.agent_store.get(session, agent_id)
            assert agent is not None
            assert agent.description == "first"

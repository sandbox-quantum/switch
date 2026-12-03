"""Registration and the agent's human display name.

What is load-bearing here is that the Matrix client keeps the *identifier*
as its display name: the bridges recognise an agent's own echo coming back
from a platform by matching `sender_name`, so a human name on the client would
make an agent re-import its own messages as a stranger and appear in the room
twice.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_display_name import InvalidDisplayName
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.db.models import Agent, Client
from tests.switch_core.bridges.agent.protocol.registration_harness import (
    FakeClientLifecycle,
    make_owner,
    make_service,
    register,
)


async def _agent(
    svc: AgentCore,
    session_factory: async_sessionmaker[AsyncSession],
    agent_id: str,
) -> Agent:
    async with session_factory() as session:
        agent = await svc.agent_store.get(session, agent_id)
    assert agent is not None
    return agent


class TestTransportIdentityStaysTheIdentifier:
    async def test_a_display_name_does_not_reach_the_transport(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc = make_service(session_factory)
        owner_id = await make_owner(session_factory)
        agent_id = await register(svc, "switchdev", owner_id, display_name="Switch Dev")

        agent = await _agent(svc, session_factory, agent_id)
        assert agent.display_name == "Switch Dev"
        assert agent.name == "switchdev"

        # What the bridges match on is the identifier, not the human name.
        lifecycle = svc.client_lifecycle
        assert isinstance(lifecycle, FakeClientLifecycle)
        assert lifecycle.requested_display_names == ["switchdev"]

        async with session_factory() as session:
            client = await session.get(Client, agent.client_id)
        assert client is not None
        assert client.display_name == "switchdev"

    async def test_registering_without_one_stores_null(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc = make_service(session_factory)
        owner_id = await make_owner(session_factory)
        agent_id = await register(svc, "plain", owner_id)

        agent = await _agent(svc, session_factory, agent_id)
        assert agent.display_name is None


class TestDisplayNameValidationAtRegistration:
    async def test_blank_collapses_to_null(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc = make_service(session_factory)
        owner_id = await make_owner(session_factory)
        agent_id = await register(svc, "blank", owner_id, display_name="   ")

        agent = await _agent(svc, session_factory, agent_id)
        assert agent.display_name is None

    async def test_a_newline_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc = make_service(session_factory)
        owner_id = await make_owner(session_factory)
        with pytest.raises(InvalidDisplayName):
            await register(svc, "forged", owner_id, display_name="Switch\nDev")

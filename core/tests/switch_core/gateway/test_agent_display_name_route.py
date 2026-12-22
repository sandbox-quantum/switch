"""The gateway route that sets, changes, and clears an agent's display name.

Exercised against real Postgres with real stores, like the other gateway route
tests: ownership is enforced, a name that would break a message header is
refused at write time, and clearing is expressible and lands as NULL.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_display_name import MAX_DISPLAY_NAME_LENGTH
from switch_core.bridges.agent.protocol.agent_core import AgentRenameRefused
from switch_core.db.stores.agent_store import AgentStore
from switch_core.gateway.agents import update_agent_display_name
from switch_core.gateway.schemas import UpdateAgentDisplayNameRequest
from tests.switch_core.gateway.agent_route_harness import (
    add_agent,
    add_user,
    is_admin,
)


class _NoBridgeProtocol:
    """Stands in for AgentCore: these routes only ask it whether the platforms
    take the name, and tell it the agent changed."""

    async def check_display_name(self, agent_id: str, display_name: str | None) -> None:
        return None

    async def update_bridge_identities(self, agent_id: str) -> list[str]:
        return []


_PROTOCOL = _NoBridgeProtocol()


class _RecordingProtocol:
    """Records which agents the route told the bridges about."""

    def __init__(self) -> None:
        self.updated: list[str] = []

    async def check_display_name(self, agent_id: str, display_name: str | None) -> None:
        return None

    async def update_bridge_identities(self, agent_id: str) -> list[str]:
        self.updated.append(agent_id)
        return []


class _RefusingProtocol(_RecordingProtocol):
    """A messaging app that keeps the name for another account."""

    async def check_display_name(self, agent_id: str, display_name: str | None) -> None:
        raise AgentRenameRefused(f"Zulip already has an account named {display_name!r}")


_AGENT_STORE = AgentStore()


class _DeletedMeanwhile(_RecordingProtocol):
    """The agent is deleted while the platforms are asked: before the check
    reads it, which then finds no agent, or after."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], *, before: bool
    ) -> None:
        super().__init__()
        self._session_factory = session_factory
        self._before = before

    async def check_display_name(self, agent_id: str, display_name: str | None) -> None:
        async with self._session_factory() as session:
            await _AGENT_STORE.delete(session, agent_id)
            await session.commit()
        if self._before:
            raise ValueError(f"Agent not found: {agent_id}")


_NAME = "Switch Dev"
_OTHER_NAME = "Switch Reviewer"
_CHATS: Any = SimpleNamespace(agent_changed=AsyncMock())


class TestUpdateAgentDisplayName:
    async def test_a_name_a_messaging_app_refuses_changes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        protocol = _RefusingProtocol()
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            with pytest.raises(HTTPException) as refused:
                await update_agent_display_name(
                    agent.id,
                    UpdateAgentDisplayNameRequest(display_name="Ops"),
                    session,
                    _AGENT_STORE,
                    protocol,  # type: ignore[arg-type]
                    owner,
                    await is_admin(session, owner),
                    _CHATS,
                )

            assert refused.value.status_code == 400
            assert "'Ops'" in str(refused.value.detail)
            stored = await _AGENT_STORE.get(session, agent.id)
            assert stored is not None
            await session.refresh(stored)
            assert stored.display_name is None
            assert protocol.updated == []

    async def test_owner_can_set_a_display_name(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        protocol = _RecordingProtocol()
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            summary = await update_agent_display_name(
                agent.id,
                UpdateAgentDisplayNameRequest(display_name=_NAME),
                session,
                _AGENT_STORE,
                protocol,  # type: ignore[arg-type]
                owner,
                await is_admin(session, owner),
                _CHATS,
            )

            assert summary.display_name == _NAME
            # The identifier is untouched: it is what the agent is addressed by.
            assert summary.name == "switchdev"
            stored = await _AGENT_STORE.get(session, agent.id)
            assert stored is not None
            assert stored.display_name == _NAME

        assert protocol.updated == [agent.id]

    async def test_surrounding_whitespace_is_trimmed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            summary = await update_agent_display_name(
                agent.id,
                UpdateAgentDisplayNameRequest(display_name="  Switch Dev  "),
                session,
                _AGENT_STORE,
                _PROTOCOL,  # type: ignore[arg-type]
                owner,
                await is_admin(session, owner),
                _CHATS,
            )

            assert summary.display_name == _NAME

    async def test_owner_can_change_an_existing_display_name(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(
                session, name="switchdev", owner_id=owner.id, display_name=_NAME
            )

            summary = await update_agent_display_name(
                agent.id,
                UpdateAgentDisplayNameRequest(display_name=_OTHER_NAME),
                session,
                _AGENT_STORE,
                _PROTOCOL,  # type: ignore[arg-type]
                owner,
                await is_admin(session, owner),
                _CHATS,
            )

            assert summary.display_name == _OTHER_NAME

    @pytest.mark.parametrize("cleared", [None, "   "])
    async def test_null_or_blank_clears_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        cleared: str | None,
    ) -> None:
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(
                session, name="switchdev", owner_id=owner.id, display_name=_NAME
            )

            summary = await update_agent_display_name(
                agent.id,
                UpdateAgentDisplayNameRequest(display_name=cleared),
                session,
                _AGENT_STORE,
                _PROTOCOL,  # type: ignore[arg-type]
                owner,
                await is_admin(session, owner),
                _CHATS,
            )

            assert summary.display_name is None
            stored = await _AGENT_STORE.get(session, agent.id)
            assert stored is not None
            assert stored.display_name is None

    async def test_non_owner_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            other = await add_user(session, name="other")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            with pytest.raises(HTTPException) as exc:
                await update_agent_display_name(
                    agent.id,
                    UpdateAgentDisplayNameRequest(display_name=_NAME),
                    session,
                    _AGENT_STORE,
                    _PROTOCOL,  # type: ignore[arg-type]
                    other,
                    await is_admin(session, other),
                    _CHATS,
                )

            assert exc.value.status_code == 403
            stored = await _AGENT_STORE.get(session, agent.id)
            assert stored is not None
            assert stored.display_name is None

    async def test_admin_can_set_one_on_an_agent_they_do_not_own(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            admin = await add_user(session, name="admin", role="admin")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            summary = await update_agent_display_name(
                agent.id,
                UpdateAgentDisplayNameRequest(display_name=_NAME),
                session,
                _AGENT_STORE,
                _PROTOCOL,  # type: ignore[arg-type]
                admin,
                await is_admin(session, admin),
                _CHATS,
            )

            assert summary.display_name == _NAME

    async def test_unknown_agent_is_404(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await add_user(session, name="owner")

            with pytest.raises(HTTPException) as exc:
                await update_agent_display_name(
                    "no-such-agent",
                    UpdateAgentDisplayNameRequest(display_name=_NAME),
                    session,
                    _AGENT_STORE,
                    _PROTOCOL,  # type: ignore[arg-type]
                    owner,
                    await is_admin(session, owner),
                    _CHATS,
                )

            assert exc.value.status_code == 404

    @pytest.mark.parametrize("before", [True, False], ids=["before", "after"])
    async def test_an_agent_deleted_during_the_check_is_404(
        self, session_factory: async_sessionmaker[AsyncSession], before: bool
    ) -> None:
        protocol = _DeletedMeanwhile(session_factory, before=before)
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            with pytest.raises(HTTPException) as exc:
                await update_agent_display_name(
                    agent.id,
                    UpdateAgentDisplayNameRequest(display_name=_NAME),
                    session,
                    _AGENT_STORE,
                    protocol,  # type: ignore[arg-type]
                    owner,
                    await is_admin(session, owner),
                    _CHATS,
                )

            assert exc.value.status_code == 404
            assert protocol.updated == []

    @pytest.mark.parametrize(
        "bad_name",
        [
            "Switch\nDev",
            "Switch\rDev",
            "Switch\x00Dev",
            "S" * (MAX_DISPLAY_NAME_LENGTH + 1),
        ],
    )
    async def test_unsafe_names_are_400_not_stored(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        bad_name: str,
    ) -> None:
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            with pytest.raises(HTTPException) as exc:
                await update_agent_display_name(
                    agent.id,
                    UpdateAgentDisplayNameRequest(display_name=bad_name),
                    session,
                    _AGENT_STORE,
                    _PROTOCOL,  # type: ignore[arg-type]
                    owner,
                    await is_admin(session, owner),
                    _CHATS,
                )

            assert exc.value.status_code == 400
            stored = await _AGENT_STORE.get(session, agent.id)
            assert stored is not None
            assert stored.display_name is None


class TestBridgesHearOfTheChange:
    async def test_a_refused_change_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        protocol = _RecordingProtocol()
        async with session_factory() as session:
            owner = await add_user(session, name="owner")
            agent = await add_agent(session, name="switchdev", owner_id=owner.id)

            with pytest.raises(HTTPException):
                await update_agent_display_name(
                    agent.id,
                    UpdateAgentDisplayNameRequest(display_name="Bad\nName"),
                    session,
                    _AGENT_STORE,
                    protocol,  # type: ignore[arg-type]
                    owner,
                    await is_admin(session, owner),
                    _CHATS,
                )

        assert protocol.updated == []

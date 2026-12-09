"""`add_agents_to_room`'s `once_recorded`: what it posts lands ahead of the
agent's greeting, because it runs after the agent is recorded and before
the agent's membership row (which sets the greeting off) is written."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, Room
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_service import RoomService
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

SessionFactory = async_sessionmaker[AsyncSession]


class _Listeners:
    def invalidate(self, *_: Any) -> None:
        return None

    def invalidate_agent(self, *_: Any) -> None:
        return None


class _Provisioning:
    def __init__(self, steps: list[str]) -> None:
        self._steps = steps

    async def invite_to_room(
        self, transport_room_id: str, transport_user_id: str
    ) -> None:
        self._steps.append(f"invite {transport_user_id}")


class _RunningClient:
    def __init__(self, client_id: str, transport_user_id: str) -> None:
        self.client_id = client_id
        self.transport_user_id = transport_user_id


class _Clients:
    """The running agent clients, and no admin client (so no room line)."""

    def __init__(self, agent: Agent, transport_user_id: str) -> None:
        self._agent = agent
        self._client = _RunningClient(agent.client_id, transport_user_id)

    def get_tenant_agent(self, agent_id: str, tenant_id: str) -> _RunningClient | None:
        return self._client if agent_id == self._agent.id else None

    def get_by_type(self, client_type: str, tenant_id: str) -> list[Any]:
        return []


class _ConcurrentlyAddedRoomStore(RoomStore):
    """Another add puts the agents in first, so this call inserts nothing."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def add_agents(
        self,
        session: AsyncSession,
        room_id: str,
        agent_ids: list[str],
        *,
        join_event_listeners: set[str] | None = None,
    ) -> list[str]:
        async with self._session_factory() as other:
            await RoomStore().add_agents(other, room_id, agent_ids)
            await other.commit()
        return await super().add_agents(
            session, room_id, agent_ids, join_event_listeners=join_event_listeners
        )


def _room_service(
    session_factory: SessionFactory,
    *,
    room_store: RoomStore,
    clients: _Clients,
    steps: list[str],
) -> RoomService:
    unused: Any = object()
    return RoomService(
        provisioning=_Provisioning(steps),  # type: ignore[arg-type]
        room_store=room_store,
        agent_store=AgentStore(),
        client_lifecycle=clients,  # type: ignore[arg-type]
        collab_lifecycle=unused,
        collab_bridge_store=unused,
        resource_service=unused,
        session_factory=session_factory,
        room_cache=_Listeners(),  # type: ignore[arg-type]
    )


async def _room_and_agent(session_factory: SessionFactory) -> tuple[str, Agent]:
    async with session_factory() as session:
        owner = await add_user(session, name="owner")
        room = Room(
            transport_room_id="!once:test",
            name="once",
            description="",
            owner_id=owner.id,
            read_visibility="public",
            write_visibility="public",
        )
        session.add(room)
        agent = await add_agent(session, name="helper", owner_id=owner.id)
        await session.commit()
        return room.id, agent


async def test_it_runs_once_the_agent_is_recorded_and_before_the_invite(
    session_factory: SessionFactory,
) -> None:
    room_id, agent = await _room_and_agent(session_factory)
    steps: list[str] = []

    async def once_recorded() -> None:
        async with session_factory() as session:
            recorded = await RoomStore().get_agent_ids(session, room_id)
        steps.append(f"once_recorded with {sorted(recorded)}")

    service = _room_service(
        session_factory,
        room_store=RoomStore(),
        clients=_Clients(agent, "@helper:test"),
        steps=steps,
    )
    added = await service.add_agents_to_room(
        room_id, agent_ids=[agent.id], once_recorded=once_recorded
    )

    assert added == 1
    assert steps == [f"once_recorded with {[agent.id]}", "invite @helper:test"]


async def test_it_does_not_run_when_another_add_put_the_agent_in_first(
    session_factory: SessionFactory,
) -> None:
    room_id, agent = await _room_and_agent(session_factory)
    steps: list[str] = []

    async def once_recorded() -> None:
        steps.append("once_recorded")

    service = _room_service(
        session_factory,
        room_store=_ConcurrentlyAddedRoomStore(session_factory),
        clients=_Clients(agent, "@helper:test"),
        steps=steps,
    )
    added = await service.add_agents_to_room(
        room_id, agent_ids=[agent.id], once_recorded=once_recorded
    )

    assert added == 0
    assert "once_recorded" not in steps


async def test_it_does_not_run_for_an_agent_already_in_the_room(
    session_factory: SessionFactory,
) -> None:
    room_id, agent = await _room_and_agent(session_factory)
    async with session_factory() as session:
        await RoomStore().add_agents(session, room_id, [agent.id])
        await session.commit()
    steps: list[str] = []

    async def once_recorded() -> None:
        steps.append("once_recorded")

    service = _room_service(
        session_factory,
        room_store=RoomStore(),
        clients=_Clients(agent, "@helper:test"),
        steps=steps,
    )
    added = await service.add_agents_to_room(
        room_id, agent_ids=[agent.id], once_recorded=once_recorded
    )

    assert added == 0
    assert steps == []


async def test_the_agent_is_invited_even_when_saying_so_fails(
    session_factory: SessionFactory,
) -> None:
    """A recorded agent left uninvited could not be added again: a retry
    finds it already in the room."""
    room_id, agent = await _room_and_agent(session_factory)
    steps: list[str] = []

    async def once_recorded() -> None:
        raise RuntimeError("the room line could not be posted")

    service = _room_service(
        session_factory,
        room_store=RoomStore(),
        clients=_Clients(agent, "@helper:test"),
        steps=steps,
    )
    added = await service.add_agents_to_room(
        room_id, agent_ids=[agent.id], once_recorded=once_recorded
    )

    assert added == 1
    assert steps == ["invite @helper:test"]

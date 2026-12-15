"""How far one message may reach: the agents it may name, and how long agents
may name one another in a room with no person writing (`FanOutLimits`)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_connections import (
    PROTOCOL_VERSION,
    ClientDeclaration,
)
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.db.models import Client, Room
from switch_core.db.session_scope import tenant_session
from switch_core.delivery.fan_out import (
    AgentTurnsHeld,
    FanOutLimits,
    TooManyAddressed,
    agent_turns_reached,
)
from tests.routing import (
    Process,
    add_member,
    make_agent,
    make_person,
    make_room,
    own_events,
    process_on,
    said_by,
)

SessionFactory = async_sessionmaker[AsyncSession]


def _go_live(process: Process, agent_id: str) -> None:
    """A connection for the agent in this process, so it reads as online and
    no offline notice is posted for it."""
    process.connections.open(
        agent_id=agent_id,
        connection_id=f"conn-{agent_id}",
        scope="all",
        delivery_filter="addressed",
        spawn_capable=False,
        position={OWN_EVENTS: 0},
        declaration=ClientDeclaration(speaks=PROTOCOL_VERSION),
        expected_generation=None,
    )


class _World:
    def __init__(self, process: Process, room: Room) -> None:
        self.process = process
        self.room = room
        self.agents: dict[str, tuple[str, Client]] = {}
        self.notices: list[str] = []

        async def notice(_tenant_id: str, _room_id: str, body: str) -> None:
            self.notices.append(body)

        process.router.use_notices(notice)

    async def say(self, sender: Client, body: str) -> None:
        await self.process.say(self.room, body, sender=sender)
        await self.process.idle()

    def agent(self, name: str) -> Client:
        return self.agents[name][1]

    def agent_id(self, name: str) -> str:
        return self.agents[name][0]


async def _world(
    session_factory: SessionFactory, names: list[str], fan_out: FanOutLimits
) -> tuple[_World, Client]:
    """A room holding the named agents, live, and a person."""
    process = process_on(session_factory, fan_out=fan_out)
    room = await make_room(session_factory)
    world = _World(process, room)
    for name in names:
        agent, client = await make_agent(session_factory, name)
        await add_member(session_factory, room, client, agent=agent)
        _go_live(process, agent.id)
        world.agents[name] = (agent.id, client)
    person = await make_person(session_factory, "alice")
    await add_member(session_factory, room, person)
    return world, person


async def _turns(session_factory: SessionFactory, room: Room) -> int:
    async with tenant_session(session_factory, room.tenant_id) as session:
        turns = await session.scalar(select(Room.agent_turns).where(Room.id == room.id))
    assert turns is not None
    return turns


class TestOneMessageNamesSoManyAgents:
    async def test_a_message_naming_more_agents_than_one_may_is_refused_and_not_written(
        self, session_factory: SessionFactory
    ) -> None:
        world, person = await _world(
            session_factory,
            ["ada", "bo", "cy"],
            FanOutLimits(max_addressed=2, agent_turns=0),
        )

        with pytest.raises(TooManyAddressed, match="names 3 agents.*at most 2"):
            await world.say(person, "@ada @bo @cy have a look")

        assert await said_by(session_factory, world.room, person) == []
        for name in ("ada", "bo", "cy"):
            assert await own_events(session_factory, world.agent_id(name)) == []

    async def test_a_message_within_the_limit_reaches_every_agent_it_names(
        self, session_factory: SessionFactory
    ) -> None:
        world, person = await _world(
            session_factory,
            ["ada", "bo", "cy"],
            FanOutLimits(max_addressed=2, agent_turns=0),
        )

        await world.say(person, "@ada @bo have a look")

        assert len(await own_events(session_factory, world.agent_id("ada"))) == 1
        assert len(await own_events(session_factory, world.agent_id("bo"))) == 1

    async def test_an_agent_is_held_to_the_same_limit(
        self, session_factory: SessionFactory
    ) -> None:
        world, _ = await _world(
            session_factory,
            ["ada", "bo", "cy"],
            FanOutLimits(max_addressed=1, agent_turns=0),
        )

        with pytest.raises(TooManyAddressed):
            await world.say(world.agent("ada"), "@bo @cy over to you")


class TestAgentsNamingOneAnother:
    async def test_past_the_bound_an_agents_message_to_an_agent_is_refused_and_the_room_told_once(
        self, session_factory: SessionFactory
    ) -> None:
        world, _ = await _world(
            session_factory,
            ["ada", "bo"],
            FanOutLimits(max_addressed=20, agent_turns=3),
        )
        ada, bo = world.agent("ada"), world.agent("bo")

        await world.say(ada, "@bo your turn")
        await world.say(bo, "@ada yours")
        await world.say(ada, "@bo again")
        with pytest.raises(AgentTurnsHeld, match="3 messages in a row"):
            await world.say(bo, "@ada and again")
        with pytest.raises(AgentTurnsHeld):
            await world.say(ada, "@bo please")

        assert world.notices == [agent_turns_reached(3)]
        assert len(await said_by(session_factory, world.room, bo)) == 1
        assert await _turns(session_factory, world.room) == 3

    async def test_a_person_writing_lets_them_go_on(
        self, session_factory: SessionFactory
    ) -> None:
        world, person = await _world(
            session_factory,
            ["ada", "bo"],
            FanOutLimits(max_addressed=20, agent_turns=2),
        )
        ada, bo = world.agent("ada"), world.agent("bo")
        await world.say(ada, "@bo your turn")
        await world.say(bo, "@ada yours")
        with pytest.raises(AgentTurnsHeld):
            await world.say(ada, "@bo again")

        await world.say(person, "carry on, both of you")

        assert await _turns(session_factory, world.room) == 0
        await world.say(ada, "@bo again")
        assert len(await said_by(session_factory, world.room, ada)) == 2

    async def test_an_agent_speaking_to_the_room_is_neither_counted_nor_held(
        self, session_factory: SessionFactory
    ) -> None:
        world, _ = await _world(
            session_factory,
            ["ada", "bo"],
            FanOutLimits(max_addressed=20, agent_turns=1),
        )
        ada = world.agent("ada")

        await world.say(ada, "a status update for whoever reads it")
        await world.say(ada, "and another")

        assert await _turns(session_factory, world.room) == 0
        assert world.notices == []

    async def test_a_chain_of_agents_after_each_persons_message_runs_at_the_default(
        self, session_factory: SessionFactory
    ) -> None:
        """As an official template runs: a person asks, and work passes a
        few hops between agents before a person writes again."""
        world, person = await _world(
            session_factory,
            ["strategist", "writer", "editor"],
            FanOutLimits(max_addressed=20, agent_turns=25),
        )
        strategist = world.agent("strategist")
        writer = world.agent("writer")
        editor = world.agent("editor")

        for round_ in range(5):
            await world.say(person, f"@strategist plan piece {round_}")
            await world.say(strategist, "@writer here is the outline")
            await world.say(writer, "@editor here is the draft")
            await world.say(editor, "@strategist edited, over to you")

        assert world.notices == []
        assert await _turns(session_factory, world.room) == 3
        assert len(await said_by(session_factory, world.room, editor)) == 5

    async def test_a_bound_of_zero_is_no_bound(
        self, session_factory: SessionFactory
    ) -> None:
        world, _ = await _world(
            session_factory,
            ["ada", "bo"],
            FanOutLimits(max_addressed=20, agent_turns=0),
        )
        ada, bo = world.agent("ada"), world.agent("bo")

        for _ in range(4):
            await world.say(ada, "@bo your turn")
            await world.say(bo, "@ada yours")

        assert await _turns(session_factory, world.room) == 0
        assert world.notices == []

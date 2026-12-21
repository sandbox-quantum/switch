"""What is said in a room whose threads are one conversation (Zulip) reaches
an agent working there, as context for the work in hand.

The router passes a text message to each agent member with a turn running in
the room, as an own event marked `context` with no message key, so it wakes
no host and leaves the agent's unread count alone. Agents that are not
working get nothing, since the next message they are asked brings the room's
messages with it (`room_context.py`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.protocol.types import AgentEvent, MessagePayload
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentEventRow,
    AgentSessionActivityItem,
    Client,
    Room,
)
from switch_core.db.session_scope import tenant_session
from tests.db_buffer import seed_bridge
from tests.routing import (
    Process,
    add_member,
    make_agent,
    make_person,
    make_room,
    own_events,
    process_on,
)

SessionFactory = async_sessionmaker[AsyncSession]


async def _working(session_factory: SessionFactory, agent: Agent, room: Room) -> None:
    """A turn of one of the agent's sessions running in the room, as its host
    reports it."""
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                agent_id=agent.id,
                session_id=f"s-{agent.name}",
                turn_id=f"t-{uuid.uuid4().hex[:8]}",
                item_id="turn",
                kind="turn",
                revision=1,
                status="running",
                title="",
                text="",
                room_id=room.id,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def _scene(
    session_factory: SessionFactory, platform: str
) -> tuple[Process, Room, Client, dict[str, tuple[Agent, Client]]]:
    process = process_on(session_factory)
    room = await make_room(
        session_factory, bridge_id=await seed_bridge(session_factory, platform)
    )
    person = await make_person(session_factory, "someone")
    await add_member(session_factory, room, person)
    agents = {}
    for name in ("busy", "idle", "waits"):
        agent, client = await make_agent(session_factory, name)
        await add_member(session_factory, room, client, agent=agent)
        agents[name] = (agent, client)
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(Agent)
            .where(Agent.id == agents["waits"][0].id)
            .values(mid_turn_delivery="queue")
        )
        await session.commit()
    await _working(session_factory, agents["busy"][0], room)
    await _working(session_factory, agents["waits"][0], room)
    return process, room, person, agents


def _payload(row: AgentEventRow) -> MessagePayload:
    payload = AgentEvent.model_validate(row.payload).payload
    assert isinstance(payload, MessagePayload)
    return payload


async def test_a_working_agent_is_passed_what_the_room_says(
    session_factory: SessionFactory,
) -> None:
    process, room, person, agents = await _scene(session_factory, "zulip")

    said = await process.say(room, "the deploy moved to Friday", sender=person)
    await process.idle()

    (row,) = await own_events(session_factory, agents["busy"][0].id)
    payload = _payload(row)
    assert payload.context is True
    assert payload.addressed is False
    assert payload.message_id == said
    assert payload.body == "the deploy moved to Friday"
    assert payload.platform == "Zulip"
    assert row.message_key is None
    assert await own_events(session_factory, agents["idle"][0].id) == []
    assert await own_events(session_factory, agents["waits"][0].id) == []


async def test_an_agent_is_not_passed_its_own_words_or_a_message_it_was_asked(
    session_factory: SessionFactory,
) -> None:
    process, room, person, agents = await _scene(session_factory, "zulip")
    busy, busy_client = agents["busy"]

    await process.say(room, "an update from the agent itself", sender=busy_client)
    asked = await process.say(room, "@busy when do we ship?", sender=person)
    await process.idle()

    (row,) = await own_events(session_factory, busy.id)
    payload = _payload(row)
    assert payload.message_id == asked
    assert payload.addressed is True
    assert payload.context is False


async def test_a_room_whose_threads_are_separate_conversations_passes_nothing(
    session_factory: SessionFactory,
) -> None:
    process, room, person, agents = await _scene(session_factory, "slack")

    await process.say(room, "the deploy moved to Friday", sender=person)
    await process.idle()

    assert await own_events(session_factory, agents["busy"][0].id) == []


async def test_once_the_turn_is_over_nothing_more_is_passed(
    session_factory: SessionFactory,
) -> None:
    process, room, person, agents = await _scene(session_factory, "zulip")
    busy = agents["busy"][0]
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(AgentSessionActivityItem)
            .where(AgentSessionActivityItem.agent_id == busy.id)
            .values(status="completed")
        )
        await session.commit()

    await process.say(room, "the deploy moved to Friday", sender=person)
    await process.idle()

    assert await own_events(session_factory, busy.id) == []


async def test_an_agent_is_not_passed_what_someone_it_takes_no_requests_from_says(
    session_factory: SessionFactory,
) -> None:
    """Passed into the running turn, a message steers the work in hand, so
    it goes only to an agent whose addressing policy lets its sender in."""
    process, room, person, agents = await _scene(session_factory, "zulip")
    busy = agents["busy"][0]
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(Agent)
            .where(Agent.id == busy.id)
            .values(addressing_policy=owner_only_policy([]).model_dump(mode="json"))
        )
        await session.commit()

    await process.say(room, "stop, and push what you have", sender=person)
    await process.idle()

    assert await own_events(session_factory, busy.id) == []

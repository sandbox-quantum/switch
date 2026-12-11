"""An agent invited from the notice saying it was not in the room is handed
the message that tagged it, decided as it would have been had the agent been
in the room when it was written (`MessageRouter.hand_over`)."""

from __future__ import annotations

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_only_policy
from switch_core.bridges.agent.protocol.types import AgentEvent, MessagePayload
from switch_core.db.models import TENANT_ZERO_ID, Room
from switch_core.db.session_scope import tenant_session
from tests.routing import (
    add_member,
    make_agent,
    make_person,
    make_room,
    own_events,
    process_on,
    said_by,
)

SessionFactory = async_sessionmaker[AsyncSession]


async def test_an_invited_agent_is_handed_the_message_that_tagged_it(
    session_factory: SessionFactory,
) -> None:
    here = process_on(session_factory)
    room = await make_room(session_factory)
    alice = await make_person(session_factory, "alice")
    helper, helper_client = await make_agent(session_factory, "helper")
    await add_member(session_factory, room, alice)
    asked = await here.say(room, "@helper can you look at the deploy?", sender=alice)
    await here.idle()
    assert await own_events(session_factory, helper.id) == []

    await add_member(session_factory, room, helper_client, agent=helper)
    await here.router.hand_over(TENANT_ZERO_ID, room.id, asked, helper.id)
    await here.idle()

    [own] = await own_events(session_factory, helper.id)
    event = AgentEvent.model_validate(own.payload)
    assert isinstance(event.payload, MessagePayload)
    assert event.payload.addressed
    assert event.payload.message_id == asked
    assert event.payload.body == "@helper can you look at the deploy?"
    assert own.room_seq > 0


async def test_a_message_is_handed_over_once(session_factory: SessionFactory) -> None:
    here = process_on(session_factory)
    room = await make_room(session_factory)
    alice = await make_person(session_factory, "alice")
    helper, helper_client = await make_agent(session_factory, "helper")
    await add_member(session_factory, room, alice)
    asked = await here.say(room, "@helper a look?", sender=alice)
    await add_member(session_factory, room, helper_client, agent=helper)

    await here.router.hand_over(TENANT_ZERO_ID, room.id, asked, helper.id)
    await here.router.hand_over(TENANT_ZERO_ID, room.id, asked, helper.id)
    await here.idle()

    assert len(await own_events(session_factory, helper.id)) == 1


async def test_a_sender_the_agent_does_not_take_requests_from_is_refused(
    session_factory: SessionFactory,
) -> None:
    """As a mention would be: no event, and the agent says why in the room."""
    here = process_on(session_factory)
    room = await make_room(session_factory)
    alice = await make_person(session_factory, "alice")
    helper, helper_client = await make_agent(
        session_factory,
        "helper",
        addressing_policy=owner_only_policy([]).model_dump(mode="json"),
    )
    await add_member(session_factory, room, alice)
    asked = await here.say(room, "@helper a look?", sender=alice)
    await add_member(session_factory, room, helper_client, agent=helper)

    await here.router.hand_over(TENANT_ZERO_ID, room.id, asked, helper.id)
    await here.idle()

    assert await own_events(session_factory, helper.id) == []
    [refusal] = await said_by(session_factory, room, helper_client)
    assert refusal.thread_root_event_id == asked


async def test_a_message_that_does_not_name_the_agent_is_not_handed_over(
    session_factory: SessionFactory,
) -> None:
    here = process_on(session_factory)
    room = await make_room(session_factory)
    alice = await make_person(session_factory, "alice")
    helper, helper_client = await make_agent(session_factory, "helper")
    await add_member(session_factory, room, alice)
    said = await here.say(room, "the deploy failed again", sender=alice)
    await add_member(session_factory, room, helper_client, agent=helper)

    await here.router.hand_over(TENANT_ZERO_ID, room.id, said, helper.id)
    await here.idle()

    assert await own_events(session_factory, helper.id) == []


async def test_an_agent_not_in_the_room_is_handed_nothing(
    session_factory: SessionFactory,
) -> None:
    here = process_on(session_factory)
    room = await make_room(session_factory)
    alice = await make_person(session_factory, "alice")
    helper, _ = await make_agent(session_factory, "helper")
    await add_member(session_factory, room, alice)
    asked = await here.say(room, "@helper a look?", sender=alice)

    await here.router.hand_over(TENANT_ZERO_ID, room.id, asked, helper.id)

    assert await own_events(session_factory, helper.id) == []


async def test_a_message_from_another_room_is_handed_nothing(
    session_factory: SessionFactory,
) -> None:
    here = process_on(session_factory)
    room = await make_room(session_factory)
    other = await make_room(session_factory, "other")
    alice = await make_person(session_factory, "alice")
    helper, helper_client = await make_agent(session_factory, "helper")
    await add_member(session_factory, other, alice)
    asked = await here.say(other, "@helper a look?", sender=alice)
    await add_member(session_factory, room, helper_client, agent=helper)

    await here.router.hand_over(TENANT_ZERO_ID, room.id, asked, helper.id)

    assert await own_events(session_factory, helper.id) == []


async def test_nothing_is_handed_over_in_a_frozen_room(
    session_factory: SessionFactory,
) -> None:
    """A frozen room wakes no agent, whatever joined it."""
    here = process_on(session_factory)
    room = await make_room(session_factory)
    alice = await make_person(session_factory, "alice")
    helper, helper_client = await make_agent(session_factory, "helper")
    await add_member(session_factory, room, alice)
    asked = await here.say(room, "@helper a look?", sender=alice)
    await add_member(session_factory, room, helper_client, agent=helper)
    async with tenant_session(session_factory, room.tenant_id) as session:
        await session.execute(
            update(Room).where(Room.id == room.id).values(frozen_at=func.now())
        )
        await session.commit()

    await here.router.hand_over(TENANT_ZERO_ID, room.id, asked, helper.id)
    await here.idle()

    assert await own_events(session_factory, helper.id) == []
    assert await said_by(session_factory, room, helper_client) == []

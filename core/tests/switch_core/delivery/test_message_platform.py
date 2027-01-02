"""A delivered message names the messaging app its room is on, so an agent
can follow that app's ways (a Zulip channel's topics are one conversation,
Slack shows no tables) without looking the room up first."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.types import AgentEvent, MessagePayload
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    Client,
    CollaborationBridge,
    Room,
)
from switch_core.db.session_scope import tenant_session
from tests.routing import (
    Process,
    add_member,
    make_agent,
    make_person,
    make_room,
    own_events,
    process_on,
)


async def _bridge(
    session_factory: async_sessionmaker[AsyncSession], bridge_type: str
) -> str:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge",
            type="bridge",
        )
        session.add(client)
        await session.flush()
        bridge = CollaborationBridge(
            type=bridge_type,
            display_name="the bridge",
            client_id=client.id,
            status="active",
        )
        session.add(bridge)
        await session.commit()
        return bridge.id


async def _scene(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str | None
) -> tuple[Process, Room, Client, Agent]:
    process = process_on(session_factory)
    room = await make_room(session_factory, bridge_id=bridge_id)
    someone = await make_person(session_factory, "someone")
    helper, client = await make_agent(session_factory, "helper")
    await add_member(session_factory, room, someone)
    await add_member(session_factory, room, client, agent=helper)
    return process, room, someone, helper


async def _platforms(
    session_factory: async_sessionmaker[AsyncSession], agent: Agent
) -> list[str | None]:
    payloads = [
        AgentEvent.model_validate(row.payload).payload
        for row in await own_events(session_factory, agent.id)
    ]
    assert payloads and all(isinstance(p, MessagePayload) for p in payloads)
    return [p.platform for p in payloads]  # type: ignore[union-attr]


async def test_a_message_in_a_zulip_channel_says_zulip(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge_id = await _bridge(session_factory, "zulip")
    process, room, someone, helper = await _scene(session_factory, bridge_id)

    await process.say(room, "@helper what did we decide?", sender=someone)

    assert await _platforms(session_factory, helper) == ["Zulip"]


async def test_a_file_post_says_its_platform_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bridge_id = await _bridge(session_factory, "teams")
    process, room, someone, helper = await _scene(session_factory, bridge_id)

    await process.send_file(
        room, "plan.png", sender=someone, caption="@helper does this look right?"
    )

    assert await _platforms(session_factory, helper) == ["Microsoft Teams"]


async def test_a_room_on_no_messaging_app_names_none(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    process, room, someone, helper = await _scene(session_factory, None)

    await process.say(room, "@helper hello", sender=someone)

    assert await _platforms(session_factory, helper) == [None]

"""The bridge's notice that an agent's message never reached the messaging
app reaches that agent, and nothing more. Real Postgres, through the router.

It is the one admin message that addresses anyone. It reaches the agent it
names even under a policy that admits nobody but one person, since it asks
nothing of the agent on anyone's authority. It reaches no other agent, and the
agent it reaches answers nothing on its behalf: no "no session" notice, no
refusal.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.admin_messages import (
    AUTO_REPLY_FLAG,
    RELAY_FAILED_ABOUT_KEY,
    AdminMessageType,
    admin_extra_content,
)
from switch_core.db.models import TENANT_ZERO_ID, Client
from switch_core.db.session_scope import tenant_session
from tests.routing import (
    add_member,
    make_agent,
    make_room,
    own_events,
    process_on,
    said_by,
)

SessionFactory = async_sessionmaker[AsyncSession]

_ONE_PERSON = {"rules": [{"users": ["someone"], "agents": []}]}


async def _switch(session_factory: SessionFactory) -> Client:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        client = Client(
            transport_user_id=f"@switch-admin-{uuid.uuid4().hex[:6]}:test",
            display_name="Switch",
            type="admin",
        )
        session.add(client)
        await session.commit()
        await session.refresh(client)
    return client


async def test_the_notice_reaches_the_agent_it_is_about_and_no_other(
    session_factory: SessionFactory,
) -> None:
    process = process_on(session_factory)
    room = await make_room(session_factory)
    switch = await _switch(session_factory)
    scout, scout_client = await make_agent(
        session_factory,
        "scout",
        connection_model="session_passive",
        addressing_policy=_ONE_PERSON,
    )
    other, other_client = await make_agent(
        session_factory, "other", connection_model="session_passive"
    )
    for agent, client in [(scout, scout_client), (other, other_client)]:
        await add_member(session_factory, room, client, agent=agent)
    await add_member(session_factory, room, switch)

    await process.say(
        room,
        "⚠️ scout's message didn't reach Microsoft Teams, so people there can't see it.",
        sender=switch,
        extra_content={
            **admin_extra_content(AdminMessageType.RELAY_FAILED),
            RELAY_FAILED_ABOUT_KEY: scout.id,
            AUTO_REPLY_FLAG: True,
        },
    )
    await process.idle()

    assert len(await own_events(session_factory, scout.id)) == 1
    assert await own_events(session_factory, other.id) == []
    # Offline, and behind a policy, yet it says nothing back.
    assert await said_by(session_factory, room, scout_client) == []
    assert await said_by(session_factory, room, other_client) == []


async def test_any_other_admin_notice_still_reaches_nobody(
    session_factory: SessionFactory,
) -> None:
    process = process_on(session_factory)
    room = await make_room(session_factory, channel_type="direct")
    switch = await _switch(session_factory)
    scout, scout_client = await make_agent(session_factory, "scout")
    await add_member(session_factory, room, scout_client, agent=scout)
    await add_member(session_factory, room, switch)

    await process.say(
        room,
        "Added scout to this room.",
        sender=switch,
        extra_content={
            **admin_extra_content(AdminMessageType.COMMAND_RESULT),
            RELAY_FAILED_ABOUT_KEY: scout.id,
        },
    )
    await process.idle()

    assert await own_events(session_factory, scout.id) == []

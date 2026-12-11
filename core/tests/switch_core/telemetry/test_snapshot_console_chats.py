"""Switch Console chats among the rooms the daily pass reports as active.

What someone writes in a Switch Console chat is written by their `member`
client, one per account per tenant, not by a platform identity.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.chats import CHAT_OPERATION_ID_KEY, MEMBER_CLIENT_TYPE
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    ClientRoom,
    Message,
    Room,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.telemetry.snapshot import newly_active_rooms


async def _account(
    session_factory: async_sessionmaker[AsyncSession], email: str
) -> str:
    async with session_factory() as session:
        user = User(name=email, email=email, role="user")
        session.add(user)
        await session.commit()
        return user.id


async def _console_chat(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: str,
    agent_replies: bool,
    spoke_at: datetime | None = None,
    agent_in_room: bool = True,
    channel_type: str = "direct",
) -> str:
    """`user_id` says something in a Switch Console chat with an agent, through
    their member client, and the agent answers if `agent_replies`. Returns the
    room id."""
    suffix = uuid.uuid4().hex[:8]
    at = spoke_at or datetime.now(UTC) - timedelta(hours=1)
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        member = Client(
            transport_user_id=f"@switch-member-{suffix}:test",
            display_name="person",
            type=MEMBER_CLIENT_TYPE,
            user_id=user_id,
        )
        agent = Client(
            transport_user_id=f"@agent-{suffix}:test",
            display_name="agent",
            type="agent",
        )
        room = Room(
            transport_room_id=f"!{suffix}:test",
            name=f"chat-{suffix}",
            description="",
            channel_type=channel_type,
            metadata_={"created_by_kind": "user", CHAT_OPERATION_ID_KEY: suffix},
        )
        session.add_all([member, agent, room])
        await session.flush()
        session.add(ClientRoom(client_id=member.id, room_id=room.id))
        if agent_in_room:
            session.add(ClientRoom(client_id=agent.id, room_id=room.id))
        posts = [(member, at)]
        if agent_replies:
            posts.append((agent, at + timedelta(seconds=5)))
        for seq, (sender, sent_at) in enumerate(posts, start=1):
            session.add(
                Message(
                    room_id=room.id,
                    seq=seq,
                    transport_event_id=f"$evt-{suffix}-{seq}",
                    sender_id=sender.transport_user_id,
                    sender_client_id=sender.id,
                    event_type="m.room.message",
                    msgtype="m.text",
                    body="hello",
                    content={"body": "hello"},
                    sent_at=sent_at,
                )
            )
        await session.commit()
        return room.id


async def _platform_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A room used from a messaging platform, not Switch Console, for
    comparison against the console chat in the same window."""
    suffix = uuid.uuid4().hex[:8]
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        human = Client(
            transport_user_id=f"@human-{suffix}:test", display_name="p", type="user"
        )
        agent = Client(
            transport_user_id=f"@agent-{suffix}:test",
            display_name="agent",
            type="agent",
        )
        room = Room(
            transport_room_id=f"!{suffix}:test",
            name=f"room-{suffix}",
            description="",
            metadata_={"created_by_kind": "user"},
        )
        session.add_all([human, agent, room])
        await session.flush()
        session.add(ClientRoom(client_id=agent.id, room_id=room.id))
        session.add(
            Message(
                room_id=room.id,
                seq=1,
                transport_event_id=f"$evt-{suffix}",
                sender_id=human.transport_user_id,
                sender_client_id=human.id,
                event_type="m.room.message",
                msgtype="m.text",
                body="hello",
                content={"body": "hello"},
                sent_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
        await session.commit()


async def test_a_console_chat_becoming_active_says_it_is_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    someone = await _account(session_factory, f"{uuid.uuid4().hex[:6]}@example.com")
    await _console_chat(session_factory, user_id=someone, agent_replies=True)
    await _platform_room(session_factory)

    found = await newly_active_rooms(
        session_factory, since=datetime.now(UTC) - timedelta(days=1)
    )

    assert sorted(room.console_chat for room in found) == [False, True]

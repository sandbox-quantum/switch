"""App-uninstall room flagging and 30-day automatic message/artifact purge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    Document,
    MediaBlob,
    Message,
    MessageAttachment,
    Room,
    Task,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.room_store import RoomStore
from switch_core.retention.service import RetentionService
from switch_core.tenant_context import tenant_scope

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
BUDGET = timedelta(minutes=5)


@pytest.mark.asyncio
async def test_disconnected_room_is_purged_after_30_day_grace_period(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db, db.begin():
        user = User(name="Admin", email="admin@example.invalid", role="user")
        db.add(user)
        await db.flush()
        flagged = Room(
            transport_room_id="!flagged:test",
            name="slack-general",
            description="Slack",
        )
        active = Room(
            transport_room_id="!active:test",
            name="internal",
            description="Internal",
        )
        api_key = ApiKey(
            user_id=user.id,
            key_hash="hash-u",
            encrypted_key="enc",
            label="u",
            type="agent",
        )
        client = Client(
            transport_user_id="@agent-u:test", display_name="agent-u", type="agent"
        )
        blob = MediaBlob(
            uri="switch://media/uninstall-file",
            content_type="text/plain",
            filename="doc.txt",
            size=3,
            data=b"abc",
        )
        db.add_all([flagged, active, api_key, client, blob])
        await db.flush()

        agent = Agent(
            name="agent-u",
            description="u",
            agent_type="always_on",
            connector_type="claude_code",
            integration_profile={"connection_model": "always_on"},
            client_id=client.id,
            api_key_id=api_key.id,
        )
        db.add(agent)
        await db.flush()

        m1 = Message(
            room_id=flagged.id,
            transport_event_id="$flagged-1",
            sender_id="@slack-u1:test",
            sender_name="U1",
            event_type="m.room.message",
            content={"body": "will be purged"},
            sent_at=NOW,
            seq=1,
        )
        m2 = Message(
            room_id=active.id,
            transport_event_id="$active-1",
            sender_id="@member-1:test",
            sender_name="Member",
            event_type="m.room.message",
            content={"body": "stays"},
            sent_at=NOW,
            seq=1,
        )
        db.add_all([m1, m2])
        await db.flush()
        db.add(
            MessageAttachment(
                message_id=m1.id,
                position=0,
                uri=blob.uri,
                filename="doc.txt",
                mimetype="text/plain",
                size=3,
            )
        )
        db.add(
            Task(
                room_id=flagged.id,
                requester_agent_id=agent.id,
                performer_agent_id=agent.id,
                summary="flagged task",
                description="d",
                status="completed",
            )
        )
        db.add(
            Document(
                owner_id=user.id,
                room_id=flagged.id,
                read_visibility="workspace",
                write_visibility="workspace",
                name="flagged-doc",
                description="d",
                instructions="i",
                content="body",
            )
        )
        # Flag the room as disconnected with a 30-day grace period
        await RoomStore().clear_bridge(
            db,
            flagged.id,
            disconnected_at=NOW,
            purge_after=NOW + timedelta(days=30),
        )
        flagged_id = flagged.id

    # Before 30 days: nothing purged
    with tenant_scope(TENANT_ZERO_ID):
        early = await RetentionService(session_factory).apply(
            NOW + timedelta(days=29), BUDGET
        )
    assert early.disconnected_rooms_purged == 0
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        assert (await db.scalar(select(func.count()).select_from(Message))) == 2

    # At 30 days: flagged room's messages, blob, task, and room doc are purged
    with tenant_scope(TENANT_ZERO_ID):
        due = await RetentionService(session_factory).apply(
            NOW + timedelta(days=30), BUDGET
        )
    assert due.failed == ()
    assert due.disconnected_rooms_purged == 1

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        remaining_msgs = list((await db.scalars(select(Message.transport_event_id))).all())
        assert remaining_msgs == ["$active-1"]
        assert (await db.scalar(select(func.count()).select_from(MediaBlob))) == 0
        assert (await db.scalar(select(func.count()).select_from(Task))) == 0
        assert (await db.scalar(select(func.count()).select_from(Document))) == 0
        room = await db.get(Room, flagged_id)
        assert room is not None
        assert room.bridge_disconnected_at is not None
        assert room.messages_purge_after is None

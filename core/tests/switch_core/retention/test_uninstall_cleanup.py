"""App-uninstall room flagging, reinstall cancellation, and 30-day pre-disconnect purge."""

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
    CollaborationBridge,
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
from switch_core.retention.platform_deletes import PlatformDeletions
from switch_core.retention.service import RetentionService
from switch_core.tenant_context import tenant_scope

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
BUDGET = timedelta(minutes=5)


@pytest.mark.asyncio
async def test_disconnected_room_purges_pre_disconnect_only_and_reinstall_cancels(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    before_disconnect = NOW - timedelta(hours=1)
    after_disconnect = NOW + timedelta(days=2)

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db, db.begin():
        user = User(name="Admin", email="admin@example.invalid", role="user")
        db.add(user)
        await db.flush()
        flagged = Room(
            transport_room_id="!flagged:test",
            name="slack-general",
            description="Slack",
        )
        relinked = Room(
            transport_room_id="!relinked:test",
            name="slack-relinked",
            description="Slack relinked",
        )
        bridge_client = Client(
            transport_user_id="@bridge:test",
            display_name="Slack",
            type="collaboration_bridge",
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
        db.add_all([flagged, relinked, bridge_client, api_key, client, blob])
        await db.flush()

        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=bridge_client.id,
            status="connected",
        )
        agent = Agent(
            name="agent-u",
            description="u",
            agent_type="always_on",
            connector_type="claude_code",
            integration_profile={"connection_model": "always_on"},
            client_id=client.id,
            api_key_id=api_key.id,
        )
        db.add_all([bridge, agent])
        await db.flush()

        # Pre-disconnect message (purged) and post-disconnect message (preserved)
        m_before = Message(
            room_id=flagged.id,
            transport_event_id="$flagged-before",
            sender_id="@slack-u1:test",
            sender_name="U1",
            event_type="m.room.message",
            content={"body": "pre-disconnect"},
            sent_at=before_disconnect,
            seq=1,
        )
        m_after = Message(
            room_id=flagged.id,
            transport_event_id="$flagged-after",
            sender_id="@member-1:test",
            sender_name="Member",
            event_type="m.room.message",
            content={"body": "post-disconnect Switch-only msg"},
            sent_at=after_disconnect,
            seq=2,
        )
        m_relinked = Message(
            room_id=relinked.id,
            transport_event_id="$relinked-1",
            sender_id="@slack-u1:test",
            sender_name="U1",
            event_type="m.room.message",
            content={"body": "stays because reinstalled"},
            sent_at=before_disconnect,
            seq=1,
        )
        db.add_all([m_before, m_after, m_relinked])
        await db.flush()
        db.add(
            MessageAttachment(
                message_id=m_before.id,
                position=0,
                uri=blob.uri,
                filename="doc.txt",
                mimetype="text/plain",
                size=3,
            )
        )
        db.add_all(
            [
                Task(
                    room_id=flagged.id,
                    requester_agent_id=agent.id,
                    performer_agent_id=agent.id,
                    summary="pre-disconnect task",
                    description="d",
                    status="completed",
                    created_at=before_disconnect,
                ),
                Task(
                    room_id=flagged.id,
                    requester_agent_id=agent.id,
                    performer_agent_id=agent.id,
                    summary="post-disconnect task",
                    description="d",
                    status="in_progress",
                    created_at=after_disconnect,
                ),
                Document(
                    owner_id=user.id,
                    room_id=flagged.id,
                    read_visibility="workspace",
                    write_visibility="workspace",
                    name="pre-doc",
                    description="d",
                    instructions="i",
                    content="body",
                    created_at=before_disconnect,
                ),
                Document(
                    owner_id=user.id,
                    room_id=flagged.id,
                    read_visibility="workspace",
                    write_visibility="workspace",
                    name="post-doc",
                    description="d",
                    instructions="i",
                    content="body",
                    created_at=after_disconnect,
                ),
            ]
        )
        # Flag both rooms for 30-day purge
        store = RoomStore()
        await store.clear_bridge(
            db, flagged.id, disconnected_at=NOW, purge_after=NOW + timedelta(days=30)
        )
        await store.clear_bridge(
            db, relinked.id, disconnected_at=NOW, purge_after=NOW + timedelta(days=30)
        )
        # Re-link `relinked` the next day: must cancel its scheduled purge
        await store.update_bridge(
            db,
            relinked.id,
            bridge_id=bridge.id,
            channel_type="channel_public",
            external_channel_id="C-RELINK",
        )
        flagged_id = flagged.id
        relinked_id = relinked.id

    # Before 30 days: nothing purged
    with tenant_scope(TENANT_ZERO_ID):
        early = await RetentionService(session_factory).apply(
            NOW + timedelta(days=29), BUDGET
        )
    assert early.disconnected_rooms_purged == 0

    # At 30 days: flagged room's pre-disconnect history & artifacts purged;
    # post-disconnect history & relinked room preserved
    with tenant_scope(TENANT_ZERO_ID):
        due = await RetentionService(session_factory).apply(
            NOW + timedelta(days=30), BUDGET
        )
    assert due.failed == ()
    assert due.disconnected_rooms_purged == 1

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        remaining_msgs = sorted(
            (await db.scalars(select(Message.transport_event_id))).all()
        )
        assert remaining_msgs == ["$flagged-after", "$relinked-1"]
        assert (await db.scalar(select(func.count()).select_from(MediaBlob))) == 0
        assert (await db.scalar(select(func.count()).select_from(Task))) == 1
        assert (await db.scalar(select(func.count()).select_from(Document))) == 1
        room_f = await db.get(Room, flagged_id)
        room_r = await db.get(Room, relinked_id)
        assert room_f is not None and room_f.messages_purge_after is None
        assert (
            room_r is not None
            and room_r.bridge_disconnected_at is None
            and room_r.messages_purge_after is None
        )


@pytest.mark.asyncio
async def test_channel_deletion_keeps_room_tasks_and_documents(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db, db.begin():
        user = User(name="Owner", email="owner2@example.invalid", role="user")
        db.add(user)
        await db.flush()
        room = Room(
            transport_room_id="!chan-del:test", name="chan-del", description="c"
        )
        api_key = ApiKey(
            user_id=user.id,
            key_hash="hash-c",
            encrypted_key="enc",
            label="c",
            type="agent",
        )
        client = Client(
            transport_user_id="@agent-c:test", display_name="agent-c", type="agent"
        )
        db.add_all([room, api_key, client])
        await db.flush()
        agent = Agent(
            name="agent-c",
            description="c",
            agent_type="always_on",
            connector_type="claude_code",
            integration_profile={"connection_model": "always_on"},
            client_id=client.id,
            api_key_id=api_key.id,
        )
        db.add(agent)
        await db.flush()
        db.add_all(
            [
                Message(
                    room_id=room.id,
                    transport_event_id="$ch-1",
                    sender_id="@slack-u1:test",
                    sender_name="U1",
                    event_type="m.room.message",
                    content={"body": "deleted on channel remove"},
                    sent_at=NOW,
                    seq=1,
                ),
                Task(
                    room_id=room.id,
                    requester_agent_id=agent.id,
                    performer_agent_id=agent.id,
                    summary="survives channel delete",
                    description="d",
                    status="in_progress",
                ),
                Document(
                    owner_id=user.id,
                    room_id=room.id,
                    read_visibility="workspace",
                    write_visibility="workspace",
                    name="survives-doc",
                    description="d",
                    instructions="i",
                    content="body",
                ),
            ]
        )
        room_id = room.id

    deleted = await PlatformDeletions().delete_room_messages(
        session_factory, TENANT_ZERO_ID, room_id
    )
    assert deleted == 1
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        assert (await db.scalar(select(func.count()).select_from(Message))) == 0
        assert (await db.scalar(select(func.count()).select_from(Task))) == 1
        assert (await db.scalar(select(func.count()).select_from(Document))) == 1

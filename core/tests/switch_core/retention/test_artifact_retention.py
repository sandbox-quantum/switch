"""Retention window enforcement for finalized tasks and room-scoped documents.

Open tasks, workspace-library documents (`room_id IS NULL`), references, and
packages are workspace setup / active work and must NOT be deleted by the
message retention window.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    Document,
    Package,
    Reference,
    Room,
    Task,
    User,
    package_documents,
    room_documents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.retention_store import RetentionStore
from switch_core.retention.service import RetentionService
from switch_core.tenant_context import tenant_scope

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
BUDGET = timedelta(minutes=5)


async def _seed_user_room_agent(
    session: AsyncSession,
) -> tuple[User, Room, Agent]:
    user = User(name="owner", email="owner@example.invalid", role="user")
    session.add(user)
    await session.flush()
    room = Room(
        transport_room_id="!general:test",
        name="general",
        description="General",
    )
    api_key = ApiKey(
        user_id=user.id,
        key_hash="hash-helper",
        encrypted_key="enc",
        label="helper",
        type="agent",
    )
    client = Client(
        transport_user_id="@helper:test", display_name="helper", type="agent"
    )
    session.add_all([room, api_key, client])
    await session.flush()
    agent = Agent(
        name="helper",
        description="Helper",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=api_key.id,
    )
    session.add(agent)
    await session.flush()
    return user, room, agent


@pytest.mark.asyncio
async def test_retention_window_purges_finalised_tasks_and_room_docs_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    old = NOW - timedelta(days=45)
    fresh = NOW - timedelta(days=5)

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db, db.begin():
        user, room, agent = await _seed_user_room_agent(db)
        await RetentionStore().set_policy(
            db, message_retention_days=30, user_id=user.id
        )

        # Tasks: old finalized (deleted), old open (kept), fresh finalized (kept)
        db.add_all(
            [
                Task(
                    room_id=room.id,
                    requester_agent_id=agent.id,
                    performer_agent_id=agent.id,
                    summary="old finalised task",
                    description="quotes old msg",
                    status="completed",
                    created_at=old,
                    finalised_at=old,
                ),
                Task(
                    room_id=room.id,
                    requester_agent_id=agent.id,
                    performer_agent_id=agent.id,
                    summary="old open task",
                    description="still in progress",
                    status="in_progress",
                    created_at=old,
                    finalised_at=None,
                ),
                Task(
                    room_id=room.id,
                    requester_agent_id=agent.id,
                    performer_agent_id=agent.id,
                    summary="fresh finalised task",
                    description="fresh",
                    status="completed",
                    created_at=fresh,
                    finalised_at=fresh,
                ),
            ]
        )

        # Documents: old room doc (deleted), old library doc (kept), fresh room doc (kept)
        old_room_doc = Document(
            owner_id=user.id,
            room_id=room.id,
            read_visibility="workspace",
            write_visibility="workspace",
            name="old-room-doc",
            description="d",
            instructions="i",
            content="old content",
            created_at=old,
        )
        old_lib_doc = Document(
            owner_id=user.id,
            room_id=None,
            read_visibility="workspace",
            write_visibility="workspace",
            name="old-lib-doc",
            description="d",
            instructions="i",
            content="workspace library doc stays",
            created_at=old,
        )
        fresh_room_doc = Document(
            owner_id=user.id,
            room_id=room.id,
            read_visibility="workspace",
            write_visibility="workspace",
            name="fresh-room-doc",
            description="d",
            instructions="i",
            content="fresh",
            created_at=fresh,
        )
        db.add_all([old_room_doc, old_lib_doc, fresh_room_doc])

        # References and Packages (workspace configuration — must NOT be deleted)
        old_ref = Reference(
            owner_id=user.id,
            read_visibility="workspace",
            write_visibility="workspace",
            type="github",
            name="old-ref",
            description="d",
            instructions="i",
            value={"repo": "org/repo"},
            created_at=old,
        )
        old_pkg = Package(
            owner_id=user.id,
            read_visibility="workspace",
            write_visibility="workspace",
            name="old-pkg",
            description="d",
            instructions="i",
            created_at=old,
        )
        db.add_all([old_ref, old_pkg])
        await db.flush()

        # Link old room doc to room_documents and package_documents to verify FK cleanup
        await db.execute(
            insert(room_documents).values(
                tenant_id=TENANT_ZERO_ID, room_id=room.id, document_id=old_room_doc.id
            )
        )
        await db.execute(
            insert(package_documents).values(
                tenant_id=TENANT_ZERO_ID,
                package_id=old_pkg.id,
                document_id=old_room_doc.id,
            )
        )

    with tenant_scope(TENANT_ZERO_ID):
        result = await RetentionService(session_factory).apply(NOW, BUDGET)

    assert result.failed == ()
    assert result.tasks == 1
    assert result.documents == 1

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        assert (await db.scalar(select(func.count()).select_from(Task))) == 2
        assert (await db.scalar(select(func.count()).select_from(Document))) == 2
        assert (await db.scalar(select(func.count()).select_from(Reference))) == 1
        assert (await db.scalar(select(func.count()).select_from(Package))) == 1

"""Retention window enforcement for tasks, documents, references, and packages."""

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
    package_references,
    room_documents,
    room_packages,
    room_references,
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
async def test_retention_window_purges_old_tasks_documents_references_and_packages(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    old = NOW - timedelta(days=45)
    fresh = NOW - timedelta(days=5)

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db, db.begin():
        user, room, agent = await _seed_user_room_agent(db)
        await RetentionStore().set_policy(
            db, message_retention_days=30, user_id=user.id
        )

        # Tasks
        db.add(
            Task(
                room_id=room.id,
                requester_agent_id=agent.id,
                performer_agent_id=agent.id,
                summary="old task",
                description="quotes old msg",
                status="completed",
                created_at=old,
            )
        )
        db.add(
            Task(
                room_id=room.id,
                requester_agent_id=agent.id,
                performer_agent_id=agent.id,
                summary="fresh task",
                description="fresh",
                status="completed",
                created_at=fresh,
            )
        )

        # Documents (old room doc, old library doc, fresh library doc)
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
            content="old lib",
            created_at=old,
        )
        fresh_doc = Document(
            owner_id=user.id,
            room_id=None,
            read_visibility="workspace",
            write_visibility="workspace",
            name="fresh-doc",
            description="d",
            instructions="i",
            content="fresh",
            created_at=fresh,
        )
        db.add_all([old_room_doc, old_lib_doc, fresh_doc])

        # References
        old_ref = Reference(
            owner_id=user.id,
            read_visibility="workspace",
            write_visibility="workspace",
            type="note",
            name="old-ref",
            description="d",
            instructions="i",
            value={"quote": "old"},
            created_at=old,
        )
        fresh_ref = Reference(
            owner_id=user.id,
            read_visibility="workspace",
            write_visibility="workspace",
            type="note",
            name="fresh-ref",
            description="d",
            instructions="i",
            value={"quote": "fresh"},
            created_at=fresh,
        )
        db.add_all([old_ref, fresh_ref])

        # Packages (old package + fresh package referencing old & fresh docs/refs)
        old_pkg = Package(
            owner_id=user.id,
            read_visibility="workspace",
            write_visibility="workspace",
            name="old-pkg",
            description="d",
            instructions="i",
            created_at=old,
        )
        fresh_pkg = Package(
            owner_id=user.id,
            read_visibility="workspace",
            write_visibility="workspace",
            name="fresh-pkg",
            description="d",
            instructions="i",
            created_at=fresh,
        )
        db.add_all([old_pkg, fresh_pkg])
        await db.flush()

        # Join rows across rooms and packages to ensure FKs don't block deletion.
        await db.execute(
            insert(room_documents).values(
                tenant_id=TENANT_ZERO_ID, room_id=room.id, document_id=old_lib_doc.id
            )
        )
        await db.execute(
            insert(room_references).values(
                tenant_id=TENANT_ZERO_ID, room_id=room.id, reference_id=old_ref.id
            )
        )
        await db.execute(
            insert(room_packages).values(
                tenant_id=TENANT_ZERO_ID, room_id=room.id, package_id=old_pkg.id
            )
        )
        await db.execute(
            insert(package_documents).values(
                [
                    {
                        "tenant_id": TENANT_ZERO_ID,
                        "package_id": old_pkg.id,
                        "document_id": fresh_doc.id,
                    },
                    {
                        "tenant_id": TENANT_ZERO_ID,
                        "package_id": fresh_pkg.id,
                        "document_id": old_lib_doc.id,
                    },
                ]
            )
        )
        await db.execute(
            insert(package_references).values(
                [
                    {
                        "tenant_id": TENANT_ZERO_ID,
                        "package_id": old_pkg.id,
                        "reference_id": fresh_ref.id,
                    },
                    {
                        "tenant_id": TENANT_ZERO_ID,
                        "package_id": fresh_pkg.id,
                        "reference_id": old_ref.id,
                    },
                ]
            )
        )

    # Preview counts match what will be deleted.
    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        preview = await RetentionStore().count_artifacts_before(
            db, NOW - timedelta(days=30)
        )
    assert preview == (1, 2, 1, 1)

    with tenant_scope(TENANT_ZERO_ID):
        result = await RetentionService(session_factory).apply(NOW, BUDGET)

    assert result.failed == ()
    assert result.tasks == 1
    assert result.documents == 2
    assert result.references == 1
    assert result.packages == 1

    async with tenant_session(session_factory, TENANT_ZERO_ID) as db:
        assert (await db.scalar(select(func.count()).select_from(Task))) == 1
        assert (await db.scalar(select(func.count()).select_from(Document))) == 1
        assert (await db.scalar(select(func.count()).select_from(Reference))) == 1
        assert (await db.scalar(select(func.count()).select_from(Package))) == 1

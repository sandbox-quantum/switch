"""Code-level property tests for Phase 3 Data Retention and Purge properties:

- `retention.window-records-drops`
- `retention.orphan-sweep-safe`
- `retention.org-purge-complete`
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentEventDrop,
    AgentEventRow,
    MediaBlob,
    Message,
    OidcIdentity,
    Organization,
    OrganizationAuditEvent,
    Room,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.retention.service import RetentionService
from tests.switch_core.accounts.test_organization_purge import (
    _count,
    _fill,
    _organization,
    _person,
    _purge,
)
from tests.switch_core.retention.test_service import (
    BUDGET,
    NOW,
    UPLOAD_TTL,
    _agent,
    _blob,
    _message,
    _room,
)


@pytest.mark.property("retention.window-records-drops")
async def test_retention_window_deletes_expired_events_and_records_drops(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Deleting expired `agent_events` during event retention (`EventBuffer.expire`)
    records `agent_event_drops` in the same transaction so readers know every
    deleted sequence number (preserving `delivery.no-silent-loss`)."""
    now = datetime.now(UTC)
    async with session_factory() as session:
        room = await _room(session, "ret-drops")
        old_msg = await _message(session, room, "$ret-old", age_days=60)
        recent_msg = await _message(session, room, "$ret-recent", age_days=1)
        agent = await _agent(session)
        session.add_all(
            [
                AgentEventRow(
                    agent_id=agent.id,
                    seq=1,
                    room_id=room.id,
                    room_seq=old_msg.seq,
                    message_key="$ret-old",
                    type="message",
                    payload={"body": "old"},
                    notifiable=True,
                    created_at=now - timedelta(days=60),
                ),
                AgentEventRow(
                    agent_id=agent.id,
                    seq=2,
                    room_id=room.id,
                    room_seq=recent_msg.seq,
                    message_key="$ret-recent",
                    type="message",
                    payload={"body": "recent"},
                    notifiable=True,
                    created_at=now - timedelta(hours=1),
                ),
            ]
        )
        await session.commit()
        agent_id = agent.id
        room_id = room.id

    buffer = EventBuffer(
        session_factory,
        retention_seconds=7 * 86400,
        sequence_base=0,
        rooms=RoomStore(),
        session_slots=None,
    )
    expired = await buffer.expire(TENANT_ZERO_ID)
    assert expired == 1

    async with session_factory() as session:
        kept_seqs = list(
            (
                await session.execute(
                    select(AgentEventRow.seq)
                    .where(AgentEventRow.agent_id == agent_id)
                    .order_by(AgentEventRow.seq)
                )
            ).scalars()
        )
        assert kept_seqs == [2]

        drop = await session.scalar(
            select(AgentEventDrop).where(
                AgentEventDrop.agent_id == agent_id,
                AgentEventDrop.room_id == room_id,
            )
        )
        assert drop is not None
        assert drop.dropped_through == 1
        assert all(seq > drop.dropped_through for seq in kept_seqs)


@pytest.mark.property("retention.orphan-sweep-safe")
async def test_orphan_file_sweep_keeps_referenced_files_and_deletes_orphans(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Orphan file cleanup never deletes a file still referenced by any live
    message or attachment, while unreferenced aged files are deleted."""
    live_uri = "mxc://switch.local/live-referenced"
    orphan_uri = "mxc://switch.local/orphan-unreferenced"
    async with session_factory() as session:
        room = await _room(session, "ret-orphan")
        await _blob(session, live_uri, age_days=60)
        await _blob(session, orphan_uri, age_days=60)
        await _message(
            session,
            room,
            "$live-with-file",
            age_days=1,
            attachment_uri=live_uri,
        )
        await session.commit()

    await RetentionService(session_factory, staged_upload_ttl=UPLOAD_TTL).apply(
        NOW, BUDGET
    )

    async with session_factory() as session:
        remaining = set(
            (
                await session.execute(
                    select(MediaBlob.uri).where(
                        MediaBlob.uri.in_([live_uri, orphan_uri])
                    )
                )
            ).scalars()
        )
    assert live_uri in remaining
    assert orphan_uri not in remaining


@pytest.mark.property("retention.org-purge-complete")
async def test_org_purge_removes_all_tenant_rows_and_preserves_sibling_org(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Purging an organization removes all of its workspaces, rooms, messages,
    audit events, and exclusive user accounts cleanly while leaving a sibling
    organization completely untouched."""
    org_id, (ws1, ws2) = await _organization(session_factory, 2)
    _, (other_ws,) = await _organization(session_factory, 1)
    alice = await _person(session_factory, "alice", [ws1, ws2], org_id)
    bob = await _person(session_factory, "bob", [ws1, other_ws], org_id)
    await _fill(session_factory, ws1, alice)
    await _fill(session_factory, other_ws, bob)
    purge, _, _ = _purge(session_factory)

    plan = await purge.plan(org_id)
    outcome = await purge.run(plan, f"PURGE-{datetime.now(UTC).timestamp()}")

    assert outcome.finished and outcome.failed_accounts == []
    for tid in (ws1, ws2):
        assert await _count(session_factory, Tenant, Tenant.id == tid) == 0
        assert await _count(session_factory, Room, Room.tenant_id == tid) == 0
        assert await _count(session_factory, Message, Message.tenant_id == tid) == 0
    assert await _count(session_factory, Organization, Organization.id == org_id) == 0
    assert (
        await _count(
            session_factory,
            OrganizationAuditEvent,
            OrganizationAuditEvent.organization_id == org_id,
        )
        == 0
    )
    assert await _count(session_factory, User, User.id == alice) == 0
    assert (
        await _count(session_factory, OidcIdentity, OidcIdentity.user_id == alice) == 0
    )

    # Sibling org and Bob's membership outside the purged org remain intact.
    assert await _count(session_factory, User, User.id == bob) == 1
    assert await _count(session_factory, Message, Message.tenant_id == other_ws) == 1
    assert await _count(session_factory, TenantMember, TenantMember.user_id == bob) == 1

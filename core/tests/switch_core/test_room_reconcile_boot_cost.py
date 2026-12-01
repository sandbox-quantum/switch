"""The boot repair of room clients reads what is broken, not every room.

`reconcile_room_clients` runs under the boot lock before the server listens,
so every process that starts waits on it. It asks the database only for the
rooms missing a system client or one of their agents' clients, archived
rooms left out, and reads and repairs those alone: with nothing to repair,
the rows it reads do not grow with the rooms there are.

Against real Postgres, with the real client registry.
"""

from __future__ import annotations

from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, ClientRoom, Room, room_agents
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.room_store import RoomStore
from tests.switch_core.statement_counts import StatementCounts
from tests.switch_core.test_room_service_tenant_bindings import (
    _client_room_rows,
    _FakeProvisioning,
    _registry,
    _seed_agent,
    _seed_client,
    _seed_room,
    _service,
    _TenantRecordingRoomStore,
)

ADMIN = "admin-zero"
ADMIN_USER = "@switch-admin:switch.local"


async def _whole_rooms(
    session_factory: async_sessionmaker[AsyncSession], first: int, count: int
) -> None:
    """`count` rooms with the admin client in each: nothing to repair."""
    async with session_factory() as session:
        for i in range(first, first + count):
            room_id = f"whole-{i}"
            await _seed_room(
                session,
                tenant_id=TENANT_ZERO_ID,
                room_id=room_id,
                transport_room_id=f"!{room_id}:switch.local",
            )
            await session.execute(
                insert(ClientRoom.__table__).values(
                    tenant_id=TENANT_ZERO_ID, client_id=ADMIN, room_id=room_id
                )
            )
        await session.commit()


async def _reconcile(
    session_factory: async_sessionmaker[AsyncSession],
    counts: StatementCounts,
    matrix: _FakeProvisioning,
) -> int:
    registry = _registry(session_factory, [(TENANT_ZERO_ID, ADMIN, ADMIN_USER)])
    svc = _service(
        session_factory,
        store=_TenantRecordingRoomStore(),
        clients=registry,
        matrix=matrix,
    )
    try:
        with counts.scope("reconcile") as scope:
            await svc.reconcile_room_clients()
    finally:
        await registry.stop_all()
    return scope.rows


async def test_rows_read_do_not_grow_with_whole_rooms(
    session_factory: async_sessionmaker[AsyncSession],
    statement_counts: StatementCounts,
) -> None:
    async with session_factory() as session:
        await _seed_client(
            session,
            tenant_id=TENANT_ZERO_ID,
            client_id=ADMIN,
            transport_user_id=ADMIN_USER,
        )
        await session.commit()
    await _whole_rooms(session_factory, 0, 3)
    matrix = _FakeProvisioning()
    few = await _reconcile(session_factory, statement_counts, matrix)

    await _whole_rooms(session_factory, 3, 60)
    many = await _reconcile(session_factory, statement_counts, matrix)

    assert many == few
    assert matrix.invited == []


async def test_a_room_missing_a_client_is_still_repaired_and_archived_ones_left(
    session_factory: async_sessionmaker[AsyncSession],
    statement_counts: StatementCounts,
) -> None:
    async with session_factory() as session:
        await _seed_client(
            session,
            tenant_id=TENANT_ZERO_ID,
            client_id=ADMIN,
            transport_user_id=ADMIN_USER,
        )
        await _seed_agent(
            session, tenant_id=TENANT_ZERO_ID, agent_id="fixer", client_id="fixer-c"
        )
        for room_id in ("no-admin", "no-agent", "archived"):
            await _seed_room(
                session,
                tenant_id=TENANT_ZERO_ID,
                room_id=room_id,
                transport_room_id=f"!{room_id}:switch.local",
            )
        # The agent is a member of `no-agent`, which has the admin but never
        # recorded the agent's client.
        await session.execute(
            insert(room_agents).values(
                tenant_id=TENANT_ZERO_ID, room_id="no-agent", agent_id="fixer"
            )
        )
        await session.execute(
            insert(ClientRoom.__table__).values(
                tenant_id=TENANT_ZERO_ID, client_id=ADMIN, room_id="no-agent"
            )
        )
        await session.execute(
            update(Room.__table__)
            .where(Room.__table__.c.id == "archived")
            .values(archived_at=Room.__table__.c.created_at)
        )
        await session.commit()
    await _whole_rooms(session_factory, 0, 5)

    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        assert sorted(
            await RoomStore().rooms_missing_clients(session, TENANT_ZERO_ID, [ADMIN])
        ) == ["no-admin", "no-agent"]

    await _reconcile(session_factory, statement_counts, _FakeProvisioning())

    rows = await _client_room_rows(session_factory)
    assert (TENANT_ZERO_ID, ADMIN, "no-admin") in rows
    assert (TENANT_ZERO_ID, "fixer-c", "no-agent") in rows
    assert not any(room == "archived" for _, _, room in rows)

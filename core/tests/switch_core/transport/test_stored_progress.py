"""A consumer one process owns reads from its stored cursors.

Against real PostgreSQL, two "processes" on one database, each with its own
process lease and cursor writer (`tests/ownership.py`), reading for the same
client in turn: what the first finished, the second does not repeat, and what
was written while neither read, the second delivers. A process that was taken
over without knowing it is refused when it records progress.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Collection
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Message, SwitchCoreProcess
from switch_core.db.stores.delivery_cursor_store import (
    CursorAdvance,
    DeliveryCursorStore,
)
from switch_core.db.stores.ownership_lease_store import OwnershipLeaseStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.ownership import Fence
from switch_core.process_lease import LEASE_TTL
from switch_core.tenant_context import current_tenant_id
from switch_core.transport import InboundMembership, InboundMessage
from switch_core.transport.cursors import BACKLOG_MAX_AGE, ConsumerCursors, CursorWriter
from switch_core.transport.postgres import PostgresTransport
from tests.ownership import Holder, start_holder
from tests.switch_core.statement_counts import StatementCounts
from tests.switch_core.transport.test_postgres_transport import (
    _FakeListener,
    _make_client,
    _make_room,
    _Received,
    _transport,
    _watched_room,
)


@pytest.fixture
async def two_processes(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[tuple[Holder, Holder]]:
    first = await start_holder(session_factory)
    second = await start_holder(session_factory)
    try:
        yield first, second
    finally:
        await first.stop()
        await second.stop()


async def _member_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str, str, str]:
    """A room and a client that is a member of it, its cursor written with
    the membership. Returns (room id, transport room id, client id, client
    user id)."""
    async with session_factory() as session:
        room_id, transport_room_id, client_id, user_id = await _make_room(session)
        await RoomStore().add_client(session, client_id, room_id)
        await session.commit()
    return room_id, transport_room_id, client_id, user_id


async def _say(
    session_factory: async_sessionmaker[AsyncSession],
    transport_room_id: str,
    body: str,
) -> None:
    """Write a message into the room, as someone other than the client."""
    async with session_factory() as session:
        client_id, user_id = await _make_client(session, "speaker")
        await session.commit()
    writer = _transport(session_factory, client_id=client_id, user_id=user_id)
    await writer.send_message(transport_room_id, body, sender_name=body, metered=False)


def _bodies(received: _Received) -> list[str]:
    return [
        event.body for event in received.events if isinstance(event, InboundMessage)
    ]


async def _read(
    holder: Holder,
    session_factory: async_sessionmaker[AsyncSession],
    client_id: str,
    user_id: str,
) -> tuple[PostgresTransport, _FakeListener, _Received, asyncio.Task[None]]:
    listener = _FakeListener()
    received = _Received()
    transport = _transport(
        session_factory, client_id=client_id, user_id=user_id, listener=listener
    )
    transport.register_handlers(received.handlers())
    task = await holder.receiving(transport)
    await _watched_room(transport)
    # Watching starts with a claim; the room is read from once its start is
    # known and it is subscribed.
    for _ in range(500):
        if transport._cursors:
            break
        await asyncio.sleep(0.005)
    return transport, listener, received, task


async def _drained(transport: PostgresTransport) -> None:
    for _ in range(500):
        if not transport._pending and not transport._delivering:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the transport never finished delivering")


async def _stop(
    transport: PostgresTransport, task: asyncio.Task[None], holder: Holder
) -> None:
    """Stop reading as an owner hands a client over: after the row in hand,
    with its progress stored."""
    await transport.close()
    await task
    await holder.writer.flush()


class TestAHandOver:
    async def test_the_next_owner_resumes_with_no_repeat_and_no_gap(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        two_processes: tuple[Holder, Holder],
    ) -> None:
        room_id, room, client_id, user_id = await _member_room(session_factory)
        first, second = two_processes

        reader, listener, before, task = await _read(
            first, session_factory, client_id, user_id
        )
        await _say(session_factory, room, "one")
        await _say(session_factory, room, "two")
        await listener.announce(room_id)
        await _stop(reader, task, first)
        async with session_factory() as session:
            await OwnershipLeaseStore().release_all(session, first.process_id)
            await session.commit()

        # Said while nobody read for the client.
        await _say(session_factory, room, "three")
        await _say(session_factory, room, "four")

        reader, listener, after, task = await _read(
            second, session_factory, client_id, user_id
        )
        await _drained(reader)
        await _say(session_factory, room, "five")
        await listener.announce(room_id)

        assert _bodies(before) == ["one", "two"]
        assert _bodies(after) == ["three", "four", "five"]
        await _stop(reader, task, second)

    async def test_a_reader_taken_over_unawares_is_refused_and_told(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        two_processes: tuple[Holder, Holder],
    ) -> None:
        room_id, room, client_id, user_id = await _member_room(session_factory)
        first, second = two_processes
        stale, stale_listener, _, stale_task = await _read(
            first, session_factory, client_id, user_id
        )
        # The first process stops renewing, unawares, and the second takes the
        # client over.
        async with session_factory() as session:
            await session.execute(
                update(SwitchCoreProcess)
                .where(SwitchCoreProcess.id == first.process_id)
                .values(beat_at=func.now() - LEASE_TTL - timedelta(seconds=1))
            )
            await session.commit()
        fresh, listener, received, task = await _read(
            second, session_factory, client_id, user_id
        )

        await _say(session_factory, room, "hello")
        await stale_listener.announce(room_id)
        await listener.announce(room_id)
        await first.writer.flush()
        await second.writer.flush()

        assert [fence.process_id for fence in first.lost] == [first.process_id]
        assert second.lost == []
        async with session_factory() as session:
            places = await DeliveryCursorStore().positions(
                session, client_id, [room_id]
            )
            head = await session.scalar(
                select(func.max(Message.seq)).where(Message.room_id == room_id)
            )
        assert places == {room_id: head}
        assert _bodies(received) == ["hello"]
        stale_task.cancel()
        await _stop(fresh, task, second)


class TestResuming:
    async def test_rows_too_old_to_act_on_are_stepped_over_and_counted(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        two_processes: tuple[Holder, Holder],
    ) -> None:
        room_id, room, client_id, user_id = await _member_room(session_factory)
        await _say(session_factory, room, "an hour ago")
        await _say(session_factory, room, "just now")
        async with session_factory() as session:
            await session.execute(
                update(Message)
                .where(Message.room_id == room_id, Message.body == "an hour ago")
                .values(sent_at=func.now() - BACKLOG_MAX_AGE - timedelta(hours=1))
            )
            await session.commit()
        registry = MetricsRegistry()
        install(registry)
        try:
            reader, _, received, task = await _read(
                two_processes[0], session_factory, client_id, user_id
            )
            await _drained(reader)
            counted = sum(
                number.value
                for payload in registry.collect()
                if payload.name == "switch.messages.backlog_skipped"
                for number in payload.numbers
            )
        finally:
            uninstall()

        assert _bodies(received) == ["just now"]
        assert counted == 1
        await _stop(reader, task, two_processes[0])

    async def test_a_client_that_joins_hears_its_own_arrival(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        two_processes: tuple[Holder, Holder],
    ) -> None:
        async with session_factory() as session:
            room_id, room, client_id, user_id = await _make_room(session)
            other_room, other, _, _ = await _make_room(session)
            # Reading somewhere already, so the join is to a room it is
            # watching for the first time.
            await RoomStore().add_client(session, client_id, other_room)
            await session.commit()
        reader, listener, received, task = await _read(
            two_processes[0], session_factory, client_id, user_id
        )

        await reader.join_room(room)
        await _drained(reader)

        arrivals = [
            event
            for event in received.events
            if isinstance(event, InboundMembership) and event.state_key == user_id
        ]
        assert [event.room_id for event in arrivals] == [room]
        await _stop(reader, task, two_processes[0])

    async def test_a_room_left_is_not_taken_for_a_lost_lease(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        two_processes: tuple[Holder, Holder],
    ) -> None:
        room_id, room, client_id, user_id = await _member_room(session_factory)
        holder = two_processes[0]
        cursors = await holder.cursors(client_id)
        async with session_factory() as session:
            await RoomStore().remove_client(session, client_id, room_id)
            await session.commit()

        cursors.advance(room_id, 5)
        await holder.writer.flush()

        assert holder.lost == []


class TestTheWriter:
    async def test_many_rooms_are_written_in_as_few_statements_as_one(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
        two_processes: tuple[Holder, Holder],
    ) -> None:
        holder = two_processes[0]

        async def rooms_of_a_client(count: int) -> tuple[str, list[str]]:
            async with session_factory() as session:
                client_id, _ = await _make_client(session, f"many-{count}")
                rooms = []
                for _ in range(count):
                    room_id, _, _, _ = await _make_room(session)
                    await RoomStore().add_client(session, client_id, room_id)
                    rooms.append(room_id)
                await session.commit()
            return client_id, rooms

        async def write(count: int) -> int:
            client_id, rooms = await rooms_of_a_client(count)
            cursors = await holder.cursors(client_id)
            # The loop would race this test for the batch; it is stopped and
            # the batch flushed by hand.
            holder.task.cancel()
            for room_id in rooms:
                cursors.advance(room_id, 1)
            with statement_counts.scope(f"write {count}") as scope:
                await holder.writer.flush()
            return scope.count

        one = await write(1)
        five = await write(5)

        assert five == one

    async def test_tenants_sharing_client_and_room_ids_keep_distinct_pending_cursors(
        self,
    ) -> None:
        class _FakeSession:
            async def commit(self) -> None:
                return None

        @contextlib.asynccontextmanager
        async def fake_session_factory() -> AsyncIterator[_FakeSession]:
            yield _FakeSession()

        written_by_tenant: dict[str, list[CursorAdvance]] = {}
        fail_tenants: set[str] = set()

        class _FakeCursorStore:
            async def advance(
                self,
                session: object,
                *,
                process_id: str,
                advances: Collection[CursorAdvance],
            ) -> set[tuple[str, str]]:
                tenant = current_tenant_id()
                assert tenant is not None
                if tenant in fail_tenants:
                    raise RuntimeError(f"write failed for {tenant}")
                rows = list(advances)
                written_by_tenant.setdefault(tenant, []).extend(rows)
                return {(row.client_id, row.room_id) for row in rows}

        class _FakeLeaseStore:
            async def held(
                self,
                session: object,
                *,
                kind: str,
                tokens: dict[str, int],
                process_id: str,
            ) -> set[str]:
                return set(tokens)

        store = _FakeCursorStore()
        writer = CursorWriter(
            session_factory=fake_session_factory,  # type: ignore[arg-type]
            cursors=store,  # type: ignore[arg-type]
            leases=_FakeLeaseStore(),  # type: ignore[arg-type]
            process_id="process-1",
        )
        fence_a = Fence(
            kind="client",
            key="default-agent",
            process_id="process-1",
            token=1,
            unheld_since=None,
        )
        fence_b = Fence(
            kind="client",
            key="default-agent",
            process_id="process-1",
            token=2,
            unheld_since=None,
        )
        consumer_a = ConsumerCursors(
            writer=writer,
            store=store,  # type: ignore[arg-type]
            tenant_id="tenant-a",
            client_id="default-agent",
            fence=fence_a,
            actor_role="agent",
            on_lost=lambda _: None,
        )
        consumer_b = ConsumerCursors(
            writer=writer,
            store=store,  # type: ignore[arg-type]
            tenant_id="tenant-b",
            client_id="default-agent",
            fence=fence_b,
            actor_role="agent",
            on_lost=lambda _: None,
        )

        consumer_a.advance("room-main", 50)
        consumer_a.advance("room-main", 30)
        consumer_b.advance("room-main", 10)
        assert writer.pending == 2

        fail_tenants.add("tenant-a")
        with pytest.raises(RuntimeError, match="tenant-a"):
            await writer.flush()

        assert [
            (r.client_id, r.room_id, r.seq) for r in written_by_tenant["tenant-b"]
        ] == [("default-agent", "room-main", 10)]
        assert "tenant-a" not in written_by_tenant
        assert writer.pending == 1

        fail_tenants.clear()
        await writer.flush()

        assert [
            (r.client_id, r.room_id, r.seq) for r in written_by_tenant["tenant-a"]
        ] == [("default-agent", "room-main", 50)]
        assert writer.pending == 0

    async def test_delivery_cursors_primary_key_and_migration_seed_are_tenant_scoped(
        self,
    ) -> None:
        import importlib
        import sqlite3
        from unittest.mock import patch

        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql, sqlite

        from switch_core.db.models import DeliveryCursor
        from switch_core.db.stores.delivery_cursor_store import (
            _ADVANCE,
            _SEED_MEMBERSHIPS,
        )
        from switch_core.tenant_context import tenant_scope

        assert [col.name for col in DeliveryCursor.__table__.primary_key] == [
            "tenant_id",
            "client_id",
            "room_id",
        ]
        assert "ON CONFLICT (tenant_id, client_id, room_id)" in _ADVANCE.text
        assert "ON CONFLICT (tenant_id, client_id, room_id)" in _SEED_MEMBERSHIPS.text
        assert "m.tenant_id = member.tenant_id" in _SEED_MEMBERSHIPS.text

        recorded_sql: list[str] = []

        class _CapturingSession:
            async def execute(self, stmt: object) -> None:
                compiled = stmt.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
                recorded_sql.append(str(compiled))

        with tenant_scope("tenant-a"):
            await DeliveryCursorStore().seed(
                _CapturingSession(),  # type: ignore[arg-type]
                "client-1",
                "room-general",
            )
        assert len(recorded_sql) == 1
        assert (
            "ON CONFLICT (tenant_id, client_id, room_id) DO NOTHING"
            in recorded_sql[0]
        )

        migration = importlib.import_module(
            "switch_core.migrations.versions."
            "340ead685ad6_ownership_leases_and_delivery_cursors"
        )
        created_tables: dict[str, tuple[object, ...]] = {}

        def capture_create_table(name: str, *args: object, **kwargs: object) -> None:
            created_tables[name] = args

        with (
            patch.object(migration.op, "create_table", side_effect=capture_create_table),
            patch.object(migration.op, "create_index"),
            patch.object(migration.op, "create_unique_constraint"),
            patch.object(migration.op, "drop_table"),
            patch.object(migration.op, "execute"),
        ):
            migration.upgrade()

        pk_constraints = [
            arg
            for arg in created_tables["delivery_cursors"]
            if isinstance(arg, sa.PrimaryKeyConstraint)
        ]
        assert len(pk_constraints) == 1
        assert list(pk_constraints[0]._pending_colargs) == [
            "tenant_id",
            "client_id",
            "room_id",
        ]

        downgraded_tables: dict[str, tuple[object, ...]] = {}

        def capture_downgrade_table(name: str, *args: object, **kwargs: object) -> None:
            downgraded_tables[name] = args

        with (
            patch.object(
                migration.op, "create_table", side_effect=capture_downgrade_table
            ),
            patch.object(migration.op, "create_index"),
            patch.object(migration.op, "drop_constraint"),
            patch.object(migration.op, "drop_index"),
            patch.object(migration.op, "drop_table"),
            patch.object(migration.op, "execute"),
        ):
            migration.downgrade()

        uq_constraints = [
            arg
            for arg in downgraded_tables["delivery_cursors"]
            if isinstance(arg, sa.UniqueConstraint)
        ]
        assert len(uq_constraints) == 1
        assert uq_constraints[0].name == "uq_delivery_cursors_agent_room"
        assert list(uq_constraints[0]._pending_colargs) == [
            "tenant_id",
            "agent_id",
            "room_id",
        ]

        downgraded_metadata = sa.MetaData()
        sa.Table(
            "tenants",
            downgraded_metadata,
            sa.Column("id", sa.Text(), primary_key=True),
        )
        sa.Table(
            "agents",
            downgraded_metadata,
            sa.Column("tenant_id", sa.Text(), primary_key=True),
            sa.Column("id", sa.Text(), primary_key=True),
        )
        sa.Table(
            "rooms",
            downgraded_metadata,
            sa.Column("tenant_id", sa.Text(), primary_key=True),
            sa.Column("id", sa.Text(), primary_key=True),
        )
        downgraded_table = sa.Table(
            "delivery_cursors",
            downgraded_metadata,
            *downgraded_tables["delivery_cursors"],  # type: ignore[arg-type]
        )
        downgraded_ddl = str(
            sa.schema.CreateTable(downgraded_table).compile(dialect=sqlite.dialect())
        )
        downgrade_conn = sqlite3.connect(":memory:")
        downgrade_conn.execute(downgraded_ddl)
        downgrade_conn.execute(
            "INSERT INTO delivery_cursors (tenant_id, id, agent_id, room_id, last_seq) "
            "VALUES ('tenant_a', 'cur_1', 'agent_1', 'room_1', 10)"
        )
        downgrade_conn.execute(
            "INSERT INTO delivery_cursors (tenant_id, id, agent_id, room_id, last_seq) "
            "VALUES ('tenant_b', 'cur_2', 'agent_1', 'room_1', 20)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            downgrade_conn.execute(
                "INSERT INTO delivery_cursors (tenant_id, id, agent_id, room_id, last_seq) "
                "VALUES ('tenant_a', 'cur_3', 'agent_1', 'room_1', 30)"
            )
        downgrade_conn.close()

        conn = sqlite3.connect(":memory:")
        conn.create_function("GREATEST", 2, max)
        conn.executescript(
            """
            CREATE TABLE client_rooms (
                tenant_id TEXT NOT NULL,
                client_id TEXT NOT NULL,
                room_id TEXT NOT NULL,
                UNIQUE (tenant_id, client_id, room_id)
            );
            CREATE TABLE messages (
                tenant_id TEXT NOT NULL,
                room_id TEXT NOT NULL,
                seq INTEGER NOT NULL
            );
            CREATE TABLE delivery_cursors (
                tenant_id TEXT NOT NULL,
                client_id TEXT NOT NULL,
                room_id TEXT NOT NULL,
                last_seq INTEGER NOT NULL,
                PRIMARY KEY (tenant_id, client_id, room_id)
            );
            INSERT INTO client_rooms VALUES ('tenant_a', 'client_1', 'room_general');
            INSERT INTO client_rooms VALUES ('tenant_b', 'client_1', 'room_general');
            INSERT INTO messages VALUES ('tenant_a', 'room_general', 42);
            INSERT INTO messages VALUES ('tenant_b', 'room_general', 7);
            """
        )
        conn.execute(migration._SEED_CURSORS)
        rows = conn.execute(
            "SELECT tenant_id, client_id, room_id, last_seq "
            "FROM delivery_cursors ORDER BY tenant_id"
        ).fetchall()
        conn.close()
        assert rows == [
            ("tenant_a", "client_1", "room_general", 42),
            ("tenant_b", "client_1", "room_general", 7),
        ]

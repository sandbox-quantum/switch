"""An index built by a revision without blocking writes to its table.

Against real Postgres, run the way `migrations/env.py` runs an upgrade: one
Alembic migration context, its whole upgrade in one transaction. A scratch
table stands in for `messages`.

Each test has a database of its own: a concurrent build waits for every older
transaction in its database, not only those on its table, so one another test
left open in a shared database would hold it up. A lock wait past
`lock_timeout` fails the test rather than hanging it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
import pytest_asyncio
from alembic import op
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from switch_core.db.concurrent_index import (
    ConcurrentIndexFailed,
    create_index_concurrently,
)


@pytest_asyncio.fixture
async def engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    """An engine on an empty database made for the test, and dropped after."""
    name = f"concurrent_index_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    base, _, _ = postgres_url.rpartition("/")
    engine = create_async_engine(
        f"{base}/{name}",
        connect_args={"server_settings": {"lock_timeout": "30s"}},
    )
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        await admin.dispose()


@pytest_asyncio.fixture
async def table(engine: AsyncEngine) -> AsyncIterator[str]:
    """A scratch table of a few thousand rows, dropped after the test."""
    name = f"scratch_{uuid.uuid4().hex[:12]}"
    async with engine.begin() as conn:
        await conn.execute(
            text(f"CREATE TABLE {name} (id bigserial PRIMARY KEY, v int)")
        )
        await conn.execute(
            text(f"INSERT INTO {name} (v) SELECT g FROM generate_series(1, 5000) g")
        )
    try:
        yield name
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP TABLE IF EXISTS {name}"))


async def _upgrade(engine: AsyncEngine, upgrade: Callable[[], None]) -> None:
    """Run `upgrade` as a revision's upgrade, in one transaction, as env.py
    runs one."""

    def run(connection: Connection) -> None:
        context = MigrationContext.configure(connection)
        with Operations.context(context), context.begin_transaction():
            upgrade()

    async with engine.connect() as connection:
        await connection.run_sync(run)


async def _index(engine: AsyncEngine, name: str) -> bool | None:
    """Whether the index is valid, or None when there is none."""
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text(
                    "SELECT i.indisvalid FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"
                ),
                {"name": name},
            )
        ).scalar_one_or_none()


async def _waiting_on_a_lock(engine: AsyncEngine, statement: str) -> None:
    """Until a session running `statement` waits on a lock."""
    for _ in range(200):
        async with engine.connect() as conn:
            waiting = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' AND query LIKE :statement"
                    ),
                    {"statement": f"%{statement}%"},
                )
            ).scalar_one()
        if waiting:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"nothing running {statement!r} ever waited on a lock")


async def _insert_meanwhile(
    engine: AsyncEngine, table: str, build: Callable[[], None], waits_on: str
) -> bool:
    """An insert, made while the build waits for a write still open on the
    table, as a rolling deploy's older pods make them: whether it went
    through within 2 seconds. The open write is then committed and the build
    finishes."""
    async with engine.connect() as open_write:
        await open_write.execute(text(f"INSERT INTO {table} (v) VALUES (0)"))
        building = asyncio.create_task(_upgrade(engine, build))
        try:
            await _waiting_on_a_lock(engine, waits_on)
            async with engine.connect() as send:
                await send.execute(text("SET lock_timeout = '2s'"))
                try:
                    await send.execute(text(f"INSERT INTO {table} (v) VALUES (1)"))
                    await send.commit()
                    went_through = True
                except DBAPIError:
                    went_through = False
        finally:
            await open_write.commit()
        await building
    return went_through


async def test_writes_go_on_while_the_index_is_built(
    engine: AsyncEngine, table: str
) -> None:
    index = f"ix_{table}_v"

    def upgrade() -> None:
        create_index_concurrently(index, table, "v")

    assert await _insert_meanwhile(engine, table, upgrade, "INDEX CONCURRENTLY")
    assert await _index(engine, index) is True


async def test_a_plain_build_in_the_upgrade_transaction_blocks_them(
    engine: AsyncEngine, table: str
) -> None:
    """What `create_index_concurrently` is for: the same insert, behind a
    plain `CREATE INDEX` in the upgrade's transaction, waits for the build and
    gives up."""
    index = f"ix_{table}_v"

    def upgrade() -> None:
        op.create_index(index, table, ["v"])

    assert not await _insert_meanwhile(engine, table, upgrade, "CREATE INDEX")
    assert await _index(engine, index) is True


async def test_a_failed_build_is_reported_and_leaves_no_invalid_index(
    engine: AsyncEngine, table: str
) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(f"INSERT INTO {table} (v) VALUES (1)"))  # v=1 twice
    index = f"ux_{table}_v"

    def upgrade() -> None:
        create_index_concurrently(index, table, "v", unique=True)

    with pytest.raises(
        ConcurrentIndexFailed, match="invalid index it left was dropped"
    ):
        await _upgrade(engine, upgrade)
    assert await _index(engine, index) is None


async def test_an_invalid_index_left_by_an_earlier_build_is_built_again(
    engine: AsyncEngine, table: str
) -> None:
    index = f"ux_{table}_v"
    async with engine.connect() as conn:
        await conn.execute(text(f"INSERT INTO {table} (v) VALUES (1)"))
        await conn.commit()
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        with pytest.raises(DBAPIError):
            await conn.execute(
                text(f"CREATE UNIQUE INDEX CONCURRENTLY {index} ON {table} (v)")
            )
    assert await _index(engine, index) is False
    async with engine.begin() as conn:
        await conn.execute(
            text(
                f"DELETE FROM {table} WHERE v = 1 AND id <> (SELECT min(id) FROM {table} WHERE v = 1)"
            )
        )

    def upgrade() -> None:
        create_index_concurrently(index, table, "v", unique=True)

    await _upgrade(engine, upgrade)
    assert await _index(engine, index) is True


async def test_an_index_already_built_is_left_as_it_is(
    engine: AsyncEngine, table: str
) -> None:
    """As when an operator built it by hand ahead of the upgrade."""
    index = f"ix_{table}_v"
    async with engine.begin() as conn:
        await conn.execute(text(f"CREATE INDEX {index} ON {table} (v)"))
        oid = (
            await conn.execute(
                text("SELECT CAST(:name AS regclass)::oid"), {"name": index}
            )
        ).scalar_one()

    def upgrade() -> None:
        create_index_concurrently(index, table, "v")

    await _upgrade(engine, upgrade)
    async with engine.connect() as conn:
        again = (
            await conn.execute(
                text("SELECT CAST(:name AS regclass)::oid"), {"name": index}
            )
        ).scalar_one()
    assert again == oid


def test_only_plain_names_are_taken() -> None:
    with pytest.raises(ValueError):
        create_index_concurrently("ix; DROP TABLE messages", "messages", "v")

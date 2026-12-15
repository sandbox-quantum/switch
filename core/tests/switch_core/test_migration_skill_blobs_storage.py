"""Tests for migration `a4d8e2f19c3b` (`skill_blobs` storage column and refusing downgrade)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tests.migration_templates import database_at

_CORE = Path(__file__).resolve().parents[2]
_DB = "migration_skill_blobs_storage"

_BEFORE = "f2a7c4e9b815"
_UNDER_TEST = "a4d8e2f19c3b"


def _migrate(revision: str, *, downgrade: bool = False) -> Any:
    def migrate(connection: Connection) -> None:
        config = Config(str(_CORE / "alembic.ini"))
        config.set_main_option(
            "script_location", str(_CORE / "switch_core" / "migrations")
        )
        script = ScriptDirectory.from_config(config)

        def revisions(current_revision: str, context: Any) -> Any:
            if downgrade:
                return script._downgrade_revs(revision, current_revision)
            return script._upgrade_revs(revision, current_revision)

        with EnvironmentContext(config, script, fn=revisions) as environment:
            environment.configure(connection=connection)
            with environment.begin_transaction():
                environment.run_migrations()

    return migrate


@pytest.fixture
async def engine(postgres_url: str) -> Any:
    engine = create_async_engine(await database_at(postgres_url, _DB, _BEFORE, ()))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_BEFORE))
        yield engine
    finally:
        await engine.dispose()
        admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
        await admin.dispose()


async def test_upgrade_and_downgrade_refuses_while_s3_rows_exist(
    engine: AsyncEngine,
) -> None:
    # Seed a pre-migration db blob row, then upgrade.
    async with engine.begin() as connection:
        await connection.execute(text("SET LOCAL session_replication_role = replica"))
        await connection.execute(
            text(
                "INSERT INTO skill_blobs (tenant_id, content_sha256, data, size_bytes) "
                "VALUES ('tenant-a', :sha, :data, 5)"
            ),
            {"sha": "a" * 64, "data": b"hello"},
        )

    async with engine.begin() as connection:
        await connection.run_sync(_migrate(_UNDER_TEST))

    # Existing row gets storage='db'; insert an s3 row in a second workspace
    # with no tenant GUC set, verifying the migration owner sees all workspaces.
    async with engine.begin() as connection:
        row = (
            await connection.execute(
                text(
                    "SELECT storage, data FROM skill_blobs "
                    "WHERE tenant_id = 'tenant-a' AND content_sha256 = :sha"
                ),
                {"sha": "a" * 64},
            )
        ).one()
        assert row == ("db", b"hello")

        await connection.execute(text("SET LOCAL session_replication_role = replica"))
        await connection.execute(
            text(
                "INSERT INTO skill_blobs (tenant_id, content_sha256, storage, data, size_bytes) "
                "VALUES ('tenant-b', :sha, 's3', NULL, 5)"
            ),
            {"sha": "b" * 64},
        )

    # Downgrade refuses while any s3 row exists across any workspace.
    with pytest.raises(
        RuntimeError, match="switch-skill-storage migrate --to database"
    ):
        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_BEFORE, downgrade=True))

    # Once the s3 row is moved back to db, downgrade succeeds cleanly.
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE skill_blobs SET storage = 'db', data = :data "
                "WHERE tenant_id = 'tenant-b' AND content_sha256 = :sha"
            ),
            {"sha": "b" * 64, "data": b"world"},
        )

    async with engine.begin() as connection:
        await connection.run_sync(_migrate(_BEFORE, downgrade=True))

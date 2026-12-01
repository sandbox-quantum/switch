"""The server-settings migration (`b3e7d1a9c4f2`) adds the table the
operator's auto-route switch is kept in, and takes it away again. Then up,
down and up again."""

from __future__ import annotations

from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.switch_core.test_migration_cloud_machine_backend import (
    _CORE,
    _move,
    _script,
)

_DB = "migration_server_settings"
_BEFORE = "3f7ef60b3c12"
_UNDER_TEST = "b3e7d1a9c4f2"


def test_the_revision_is_expand_only() -> None:
    revision = _script(Config(str(_CORE / "alembic.ini"))).get_revision(_UNDER_TEST)
    assert revision is not None
    assert revision.module.expand_only is True
    assert revision.down_revision == _BEFORE


async def test_the_table_holds_a_value_per_key(postgres_url: str) -> None:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
        await connection.execute(text(f'CREATE DATABASE "{_DB}"'))
    base, _, _ = postgres_url.rpartition("/")
    engine = create_async_engine(f"{base}/{_DB}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_move(_UNDER_TEST))
            await connection.execute(
                text(
                    "INSERT INTO server_settings (key, value) VALUES "
                    "('auto_route_disabled', "
                    '\'{"disabled": true, "reason": "drill"}\'::jsonb)'
                )
            )
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    text(
                        "SELECT value, updated_at IS NOT NULL FROM server_settings "
                        "WHERE key = 'auto_route_disabled'"
                    )
                )
            ).one()
        assert row == ({"disabled": True, "reason": "drill"}, True)

        async with engine.begin() as connection:
            await connection.run_sync(_move(_BEFORE, down=True))
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text("SELECT to_regclass('server_settings')"))
                is None
            )
        async with engine.begin() as connection:
            await connection.run_sync(_move(_UNDER_TEST))
    finally:
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
        await admin.dispose()

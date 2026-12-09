"""The server-settings migration (`b3e7d1a9c4f2`) adds the table the
operator's auto-route switch is kept in, and takes it away again. Then up,
down and up again."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_templates import database_at
from tests.switch_core.test_migration_cloud_machine_backend import (
    _move,
)

_DB = "migration_server_settings"
_BEFORE = "3f7ef60b3c12"
_UNDER_TEST = "b3e7d1a9c4f2"


async def test_the_table_holds_a_value_per_key(postgres_url: str) -> None:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    engine = create_async_engine(await database_at(postgres_url, _DB, _BEFORE, ()))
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

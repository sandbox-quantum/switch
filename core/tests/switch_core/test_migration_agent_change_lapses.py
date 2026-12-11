"""Agent changes that expired before `b8d3f1a6c2e4` are never announced.

The lapse sweep announces each held change that expired and is not yet
claimed. Rows written before the revision expired long ago and lack the
fields the new notice needs, so the revision marks every expired one as
claimed. This seeds held requests across two tenants, runs the migration, and
checks only the expired changes are claimed and the sweep's lookup finds
nothing to announce.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.switch_core.test_migration_oidc_identities_backfill import _upgrade_to

_DB = "migration_agent_change_lapses"
_PRE_MIGRATION_REVISION = "f4b9c2e8a3d1"
_MIGRATION_UNDER_TEST = "b8d3f1a6c2e4"


@pytest.fixture
async def migration_url(postgres_url: str) -> Any:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
        await connection.execute(text(f'CREATE DATABASE "{_DB}"'))
    await admin.dispose()

    base, _, _ = postgres_url.rpartition("/")
    try:
        yield f"{base}/{_DB}"
    finally:
        admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
        await admin.dispose()


async def test_only_changes_that_already_expired_are_claimed(
    migration_url: str,
) -> None:
    engine = create_async_engine(migration_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            # The rows' tenants and rooms are beside the point here, so their
            # foreign keys are not checked while seeding.
            await connection.execute(
                text("SET LOCAL session_replication_role = replica")
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO pending_agent_requests
                        (tenant_id, room_id, kind, target_key, payload, expires_at)
                    VALUES
                        ('tenant-a', 'room-a', 'change', 'old', '{"agent_name": "old"}',
                         now() - interval '3 days'),
                        ('tenant-b', 'room-b', 'change', 'live', '{"agent_name": "live"}',
                         now() + interval '1 minute'),
                        ('tenant-b', 'room-b', 'delete', 'agent-1', '{}',
                         now() - interval '1 day')
                    """
                )
            )

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        "SELECT target_key, lapsed_at = expires_at, lapsed_at IS NULL "
                        "FROM pending_agent_requests ORDER BY target_key"
                    )
                )
            ).all()
            due = (
                (
                    await connection.execute(
                        text(
                            "SELECT * FROM tenants_with_agent_changes_lapsed("
                            "(now() + interval '1 hour')::text)"
                        )
                    )
                )
                .scalars()
                .all()
            )
    finally:
        await engine.dispose()

    assert [tuple(row) for row in rows] == [
        ("agent-1", None, True),
        ("live", None, True),
        ("old", True, False),
    ]
    # Only the live one, once it expires: nothing from before the revision.
    assert due == ["tenant-b"]

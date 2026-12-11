"""`63672a65f361` lets a turn have no status message on a platform that cannot
edit one, turning WhatsApp's made-up `turn:` references into null (and only
WhatsApp's), and adds
what that platform needs to post each problem and outcome once. Its downgrade
gives the references back."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

_CORE = Path(__file__).resolve().parents[2]
_DB = "migration_posts_on_platforms_that_cannot_edit"

_PRE_MIGRATION_REVISION = "c7d2e9a4f816"
_MIGRATION_UNDER_TEST = "63672a65f361"


def _script_directory(config: Config) -> ScriptDirectory:
    config.set_main_option("script_location", str(_CORE / "switch_core" / "migrations"))
    return ScriptDirectory.from_config(config)


def _migrate(revision: str, *, downgrade: bool) -> Any:
    def migrate(connection: Connection) -> None:
        config = Config(str(_CORE / "alembic.ini"))
        script = _script_directory(config)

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
async def database_url(postgres_url: str) -> Any:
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


async def _posts(connection: AsyncConnection) -> dict[str, str | None]:
    rows = await connection.execute(
        text("SELECT turn_id, external_post_id FROM turn_status_posts")
    )
    return {turn_id: ref for turn_id, ref in rows}


async def _new_columns(connection: AsyncConnection) -> set[tuple[str, str]]:
    rows = await connection.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE (table_name, column_name) IN "
            "(('approval_request_posts', 'outcome_posted_at'), "
            "('turn_status_posts', 'attention_summary'))"
        )
    )
    return {(table, column) for table, column in rows}


async def _post_ref_nullable(connection: AsyncConnection) -> bool:
    nullable = await connection.scalar(
        text(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'turn_status_posts' "
            "AND column_name = 'external_post_id'"
        )
    )
    return nullable == "YES"


async def test_turn_references_become_null_and_come_back(database_url: str) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                _migrate(_PRE_MIGRATION_REVISION, downgrade=False)
            )
            # Foreign keys to tenants, bridges and agents are beside the point.
            await connection.execute(
                text("SET LOCAL session_replication_role = replica")
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO collaboration_bridges
                        (tenant_id, id, type, display_name, client_id, status)
                    VALUES ('t', 'wa-bridge', 'whatsapp', 'WhatsApp', 'c1', 'active'),
                           ('t', 'slack-bridge', 'slack', 'Slack', 'c2', 'active')
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO turn_status_posts
                        (tenant_id, bridge_id, agent_id, session_id, turn_id,
                         external_channel_id, external_post_id)
                    VALUES ('t', 'wa-bridge', 'a', 's', 'wa', 'US.1', 'turn:wa'),
                           ('t', 'slack-bridge', 'a', 's', 'slack', 'C1',
                            '1700000000.0001'),
                           ('t', 'slack-bridge', 'a', 's', 'odd', 'C1', 'turn:odd')
                    """
                )
            )

        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_MIGRATION_UNDER_TEST, downgrade=False))
            assert await _posts(connection) == {
                "wa": None,
                "slack": "1700000000.0001",
                "odd": "turn:odd",
            }
            assert await _post_ref_nullable(connection)
            assert await _new_columns(connection) == {
                ("approval_request_posts", "outcome_posted_at"),
                ("turn_status_posts", "attention_summary"),
            }

        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_PRE_MIGRATION_REVISION, downgrade=True))
            assert await _posts(connection) == {
                "wa": "turn:wa",
                "slack": "1700000000.0001",
                "odd": "turn:odd",
            }
            assert not await _post_ref_nullable(connection)
            assert await _new_columns(connection) == set()
    finally:
        await engine.dispose()

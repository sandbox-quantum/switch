"""`7b4d2e9c1a30` gives a pending decision a post's group, and `5f2c8e1a9d47`
leaves `decision_settings.backend` the server default or the workspace's
endpoint: saved model choices become the server default, an older release's
`none` becomes the server default with the workspace's default routing
`follow_ups`, and the downgrade gives the old schema back."""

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
_DB = "migration_decision_no_model_choice"

_BEFORE = "8e3f1a6c2d94"
_PENDING_POSTS = "7b4d2e9c1a30"
_NO_MODEL_CHOICE = "5f2c8e1a9d47"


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


async def _tenants(connection: AsyncConnection, *tenants: str) -> None:
    for tenant in tenants:
        await connection.execute(
            text("INSERT INTO tenants (id, slug, name) VALUES (:t, :t, :t)"),
            {"t": tenant},
        )


async def _insert(
    connection: AsyncConnection,
    tenant: str,
    backend: str,
    *,
    endpoint: str | None = None,
    key: str | None = None,
    threshold: float | None = None,
) -> None:
    await connection.execute(
        text(
            "INSERT INTO decision_settings "
            "(tenant_id, backend, endpoint, api_key_encrypted, threshold) "
            "VALUES (:t, :b, :e, :k, :th)"
        ),
        {"t": tenant, "b": backend, "e": endpoint, "k": key, "th": threshold},
    )


async def _rows(connection: AsyncConnection) -> dict[str, tuple[Any, ...]]:
    rows = await connection.execute(
        text(
            "SELECT tenant_id, backend, endpoint, api_key_encrypted, threshold "
            "FROM decision_settings"
        )
    )
    return {tenant: tuple(rest) for tenant, *rest in rows}


async def test_model_choices_become_the_server_default_and_back(
    database_url: str,
) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_BEFORE, downgrade=False))
            await _tenants(connection, "a", "b", "c", "d", "e")
            await _insert(
                connection, "a", "haiku_anthropic", key="enc-a", threshold=0.7
            )
            await _insert(connection, "b", "gemini")
            await _insert(
                connection, "c", "endpoint", endpoint="http://c.test", key="enc-c"
            )
            await _insert(connection, "d", "self_hosted", threshold=0.5)
            await _insert(connection, "e", "haiku_bedrock")

        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_NO_MODEL_CHOICE, downgrade=False))
            assert await _rows(connection) == {
                "a": ("server_default", None, None, 0.7),
                "b": ("server_default", None, None, None),
                "c": ("endpoint", "http://c.test", "enc-c", None),
                "d": ("server_default", None, None, 0.5),
                "e": ("server_default", None, None, None),
            }
            for refused in ("gemini", "none", "haiku_anthropic"):
                with pytest.raises(Exception, match="ck_decision_settings_backend"):
                    async with connection.begin_nested():
                        await connection.execute(
                            text(
                                "UPDATE decision_settings SET backend = :b "
                                "WHERE tenant_id = 'c'"
                            ),
                            {"b": refused},
                        )
            # A row written for another setting uses the server default.
            await _tenants(connection, "f")
            await connection.execute(
                text("INSERT INTO decision_settings (tenant_id) VALUES ('f')")
            )
            assert (await _rows(connection))["f"][0] == "server_default"

        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_BEFORE, downgrade=True))
            assert await _rows(connection) == {
                "c": ("endpoint", "http://c.test", "enc-c", None),
            }
            await _insert(connection, "a", "gemini")
            with pytest.raises(Exception, match="ck_decision_settings_backend"):
                async with connection.begin_nested():
                    await _insert(connection, "b", "server_default")
    finally:
        await engine.dispose()


async def test_none_becomes_the_server_default_routing_follow_ups(
    database_url: str,
) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_PENDING_POSTS, downgrade=False))
            await _tenants(connection, "a", "b")
            await _insert(connection, "a", "none", threshold=0.4)
            await _insert(connection, "b", "endpoint", endpoint="http://b.test")
            # The room routing migration adds the column; it comes first in
            # the chain.
            columns = await connection.execute(
                text(
                    "SELECT 1 FROM information_schema.columns WHERE table_name = "
                    "'decision_settings' AND column_name = 'default_routing'"
                )
            )
            if columns.first() is None:
                await connection.execute(
                    text(
                        "ALTER TABLE decision_settings ADD COLUMN default_routing TEXT"
                    )
                )

        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_NO_MODEL_CHOICE, downgrade=False))
            rows = await connection.execute(
                text(
                    "SELECT tenant_id, backend, threshold, default_routing "
                    "FROM decision_settings ORDER BY tenant_id"
                )
            )
            assert [tuple(row) for row in rows] == [
                ("a", "server_default", 0.4, "follow_ups"),
                ("b", "endpoint", None, None),
            ]
    finally:
        await engine.dispose()


async def test_none_without_the_default_routing_column_stops_the_migration(
    database_url: str,
) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_PENDING_POSTS, downgrade=False))
            columns = await connection.execute(
                text(
                    "SELECT 1 FROM information_schema.columns WHERE table_name = "
                    "'decision_settings' AND column_name = 'default_routing'"
                )
            )
            if columns.first() is not None:
                pytest.skip("the room routing migration has added the column")
            await _tenants(connection, "a")
            await _insert(connection, "a", "none")

        with pytest.raises(RuntimeError, match="default_routing"):
            async with engine.begin() as connection:
                await connection.run_sync(_migrate(_NO_MODEL_CHOICE, downgrade=False))

        async with engine.begin() as connection:
            assert await _rows(connection) == {"a": ("none", None, None, None)}
    finally:
        await engine.dispose()


async def test_a_pending_decision_carries_a_posts_group(database_url: str) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_PENDING_POSTS, downgrade=False))
            columns = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'pending_decisions' "
                    "AND column_name IN ('group_id', 'from_seq')"
                )
            )
            assert {row[0] for row in columns} == {"group_id", "from_seq"}

        async with engine.begin() as connection:
            await connection.run_sync(_migrate(_BEFORE, downgrade=True))
            columns = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'pending_decisions' "
                    "AND column_name IN ('group_id', 'from_seq')"
                )
            )
            assert columns.first() is None
    finally:
        await engine.dispose()

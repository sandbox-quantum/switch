"""The oidc_identities backfill migration moves real data correctly.

`test_migration_parity.py` replays the chain into an *empty* database, so it
can never catch a bug in the data the `04f27f37e474` migration moves — a
lost, duplicated or misattributed row would pass every other test and only
show up against a deployment's actual `users` table. This test seeds rows the
way years of real logins would have left them, stops the chain one revision
short of the migration under test, then runs it and inspects what came out.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_templates import database_at

_CORE = Path(__file__).resolve().parents[2]
_BACKFILL_DB = "migration_oidc_identities_backfill"

_PRE_MIGRATION_REVISION = "c8e4a10b7f36"
_MIGRATION_UNDER_TEST = "04f27f37e474"


def _script_directory(config: Config) -> ScriptDirectory:
    config.set_main_option("script_location", str(_CORE / "switch_core" / "migrations"))
    return ScriptDirectory.from_config(config)


def _upgrade_to(revision: str) -> Any:
    def upgrade(connection: Connection) -> None:
        config = Config(str(_CORE / "alembic.ini"))
        script = _script_directory(config)

        def do_upgrade(current_revision: str, context: Any) -> Any:
            return script._upgrade_revs(revision, current_revision)

        with EnvironmentContext(config, script, fn=do_upgrade) as environment:
            environment.configure(connection=connection)
            with environment.begin_transaction():
                environment.run_migrations()

    return upgrade


@pytest.fixture
async def backfill_url(postgres_url: str) -> Any:
    url = await database_at(postgres_url, _BACKFILL_DB, _PRE_MIGRATION_REVISION, ())
    try:
        yield url
    finally:
        admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{_BACKFILL_DB}"'))
        await admin.dispose()


async def test_backfill_migrates_full_pairs_and_legacy_rows_and_leaves_others_alone(
    backfill_url: str,
) -> None:
    engine = create_async_engine(backfill_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    INSERT INTO users (id, name, email, role, password_hash, metadata)
                    VALUES
                        ('full', 'Full', 'full@example.com', 'user', NULL,
                         '{"oidc_iss": "https://idp.example", "oidc_sub": "okta|9"}'),
                        ('legacy', 'Legacy', 'legacy@example.com', 'user', NULL,
                         '{"oidc_sub": "okta|7"}'),
                        ('password', 'Password', 'password@example.com', 'user',
                         'bcrypt-hash', NULL)
                    """
                )
            )

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.connect() as connection:
            identities = (
                await connection.execute(
                    text(
                        "SELECT user_id, iss, sub FROM oidc_identities ORDER BY user_id"
                    )
                )
            ).all()
            metadata = (
                await connection.execute(
                    text("SELECT id, metadata FROM users ORDER BY id")
                )
            ).all()
    finally:
        await engine.dispose()

    assert identities == [
        ("full", "https://idp.example", "okta|9"),
        ("legacy", None, "okta|7"),
    ]

    by_id = {row.id: row.metadata for row in metadata}
    # Migrated rows lose the pair from metadata — the table is now the only
    # place it lives.
    assert by_id["full"] == {}
    assert by_id["legacy"] == {}
    # A row untouched by OIDC (no oidc_sub key, NULL metadata outright) is
    # left exactly as it was.
    assert by_id["password"] is None


async def test_backfill_allows_two_distinct_issuers_sharing_a_subject(
    backfill_url: str,
) -> None:
    # Two full-pair rows sharing a subject string but naming two different,
    # non-NULL issuers are not ambiguous: UNIQUE(iss, sub) is satisfied by
    # both, the NULL-issuer partial index doesn't apply to either, and a
    # later login matches exactly one of them by its exact (iss, sub) pair.
    # This is also the shape the coming multi-issuer tenant work will make
    # routine, so the pre-flight must not refuse it.
    engine = create_async_engine(backfill_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    INSERT INTO users (id, name, email, role, password_hash, metadata)
                    VALUES
                        ('issuer-a-user', 'A', 'issuer-a-user@example.com', 'user',
                         NULL,
                         '{"oidc_iss": "https://idp-a.example", "oidc_sub": "shared-across-issuers"}'),
                        ('issuer-b-user', 'B', 'issuer-b-user@example.com', 'user',
                         NULL,
                         '{"oidc_iss": "https://idp-b.example", "oidc_sub": "shared-across-issuers"}')
                    """
                )
            )

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.connect() as connection:
            identities = (
                await connection.execute(
                    text(
                        "SELECT user_id, iss, sub FROM oidc_identities ORDER BY user_id"
                    )
                )
            ).all()
    finally:
        await engine.dispose()

    assert identities == [
        ("issuer-a-user", "https://idp-a.example", "shared-across-issuers"),
        ("issuer-b-user", "https://idp-b.example", "shared-across-issuers"),
    ]


@pytest.mark.parametrize(
    ("first_metadata", "second_metadata", "shared_sub"),
    [
        pytest.param(
            {"oidc_sub": "okta|shared"},
            {"oidc_sub": "okta|shared"},
            "okta|shared",
            # UNIQUE(sub) WHERE iss IS NULL would reject the second INSERT
            # anyway; the pre-flight exists to fail with a message a human
            # can act on instead of a bare constraint violation.
            id="two-legacy-rows-share-a-subject",
        ),
        pytest.param(
            {"oidc_iss": "https://idp.example", "oidc_sub": "okta|shared-full"},
            {"oidc_iss": "https://idp.example", "oidc_sub": "okta|shared-full"},
            "okta|shared-full",
            # Would otherwise die on UNIQUE(iss, sub) mid-migration with no
            # indication which users are involved.
            id="two-users-share-an-identical-full-pair",
        ),
        pytest.param(
            {"oidc_sub": "okta|mixed-shared"},
            {"oidc_iss": "https://idp.example", "oidc_sub": "okta|mixed-shared"},
            "okta|mixed-shared",
            # No constraint stops either insert, and the legacy row would be
            # permanently unreachable: a later login always matches the full
            # pair via the exact (iss, sub) lookup first.
            id="a-legacy-row-shares-a-subject-with-a-full-pair",
        ),
    ],
)
async def test_backfill_refuses_an_ambiguous_subject(
    backfill_url: str,
    first_metadata: dict[str, str],
    second_metadata: dict[str, str],
    shared_sub: str,
) -> None:
    engine = create_async_engine(backfill_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    f"""
                    INSERT INTO users (id, name, email, role, password_hash, metadata)
                    VALUES
                        ('claimant-a', 'A', 'claimant-a@example.com', 'admin', NULL,
                         '{json.dumps(first_metadata)}'),
                        ('claimant-b', 'B', 'claimant-b@example.com', 'user', NULL,
                         '{json.dumps(second_metadata)}')
                    """
                )
            )

        with pytest.raises(RuntimeError, match=re.escape(shared_sub)):
            async with engine.begin() as connection:
                await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.connect() as connection:
            table_exists = await connection.execute(
                text(
                    "SELECT to_regclass('public.oidc_identities') IS NOT NULL AS exists"
                )
            )
            assert table_exists.scalar() is False
    finally:
        await engine.dispose()

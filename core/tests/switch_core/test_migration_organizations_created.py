"""The organizations-created migration (`8e3f1a6c2d94`) counts who created what.

Seeded as a deployment has it, one revision short: organizations whose audit
log names their creator, and one made for a workspace that predates
organizations, with no such record, whose `org_admin` owns it. Then up, down
and up again.
"""

from __future__ import annotations

from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.switch_core.test_migration_cloud_machine_backend import (
    _CORE,
    _move,
    _script,
)

_DB = "migration_organizations_created"
_BEFORE = "5c50c7ae76dd"
_UNDER_TEST = "8e3f1a6c2d94"

_SEED = [
    "INSERT INTO users (id, name, email, role) VALUES "
    "('founder', 'f', 'founder@example.test', 'user'), "
    "('serial', 's', 'serial@example.test', 'user'), "
    "('promoted', 'p', 'promoted@example.test', 'user'), "
    "('legacy', 'l', 'legacy@example.test', 'user'), "
    "('joiner', 'j', 'joiner@example.test', 'user')",
    "INSERT INTO organizations (id, slug, name) VALUES "
    "('acme', 'acme', 'Acme'), ('globex', 'globex', 'Globex'), "
    "('initech', 'initech', 'Initech'), ('old', 'old', 'Old')",
    # The founder made Acme and promoted someone; the serial founder made two.
    "INSERT INTO organization_audit_events "
    "(id, organization_id, actor_user_id, action, target_type, target_id) VALUES "
    "('e1', 'acme', 'founder', 'organization.created', 'organization', 'acme'), "
    "('e2', 'globex', 'serial', 'organization.created', 'organization', 'globex'), "
    "('e3', 'initech', 'serial', 'organization.created', 'organization', 'initech'), "
    "('e4', 'acme', 'founder', 'workspace.created', 'workspace', 'w')",
    "INSERT INTO organization_members (organization_id, user_id, role) VALUES "
    "('acme', 'founder', 'org_admin'), ('acme', 'promoted', 'org_admin'), "
    "('acme', 'joiner', 'member'), ('globex', 'serial', 'org_admin'), "
    "('initech', 'serial', 'org_admin'), ('old', 'legacy', 'org_admin'), "
    "('old', 'joiner', 'member')",
]


def test_the_revision_is_expand_only() -> None:
    revision = _script(Config(str(_CORE / "alembic.ini"))).get_revision(_UNDER_TEST)
    assert revision is not None
    assert revision.module.expand_only is True
    assert revision.down_revision == _BEFORE


async def test_existing_people_start_from_what_they_created(postgres_url: str) -> None:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
        await connection.execute(text(f'CREATE DATABASE "{_DB}"'))
    base, _, _ = postgres_url.rpartition("/")
    engine = create_async_engine(f"{base}/{_DB}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_move(_BEFORE))
            for statement in _SEED:
                await connection.execute(text(statement))
        async with engine.begin() as connection:
            await connection.run_sync(_move(_UNDER_TEST))
        async with engine.connect() as connection:
            counted = dict(
                (
                    await connection.execute(
                        text("SELECT id, organizations_created FROM users")
                    )
                ).all()
            )
        assert counted == {
            "founder": 1,
            "serial": 2,
            "promoted": 0,
            "legacy": 1,
            "joiner": 0,
        }

        async with engine.begin() as connection:
            await connection.run_sync(_move(_BEFORE, down=True))
        async with engine.begin() as connection:
            await connection.run_sync(_move(_UNDER_TEST))
    finally:
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
        await admin.dispose()

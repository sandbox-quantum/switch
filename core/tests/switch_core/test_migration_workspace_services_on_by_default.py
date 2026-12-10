"""`c35549201790` turns services on by default in every workspace.

`test_migration_parity.py` replays the chain into an empty database, so it
cannot see what the revision does to an existing deployment's tenants. This
seeds one workspace off by default, keeps an admin's explicit off switch in
it, stops the chain one revision short, runs it, and reads both back.
"""

from __future__ import annotations

from sqlalchemy import text

from tests.switch_core.test_migration_operator_owns_tenant_zero import (
    _drop_fixture,
    _fixture_engine,
    _upgrade_to,
)

_PRE_MIGRATION_REVISION = "038de743f2c5"
_MIGRATION_UNDER_TEST = "c35549201790"
_TENANT_ZERO_ID = "00000000-0000-0000-0000-000000000000"


async def test_every_workspace_turns_on_and_an_admins_off_switch_stays(
    postgres_url: str,
) -> None:
    engine = await _fixture_engine(postgres_url, _PRE_MIGRATION_REVISION)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO tenants (id, slug, name) VALUES ('off', 'off', 'Off')"
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO users (id, name, email, role, password_hash, metadata)
                    VALUES ('ada', 'Ada', 'ada@example.com', 'user', 'bcrypt-hash',
                            NULL)
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO workspace_service_settings
                        (tenant_id, service, enabled, updated_by)
                    VALUES ('off', 'github', false, 'ada')
                    """
                )
            )

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO tenants (id, slug, name) VALUES ('new', 'new', 'New')"
                )
            )

        async with engine.connect() as connection:
            rows = await connection.execute(
                text("SELECT id, services_on_by_default FROM tenants")
            )
            on = {row.id: row.services_on_by_default for row in rows}
            switches = (
                await connection.execute(
                    text(
                        "SELECT tenant_id, service, enabled "
                        "FROM workspace_service_settings"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
        await _drop_fixture(postgres_url)

    assert on == {_TENANT_ZERO_ID: True, "off": True, "new": True}
    assert [tuple(row) for row in switches] == [("off", "github", False)]

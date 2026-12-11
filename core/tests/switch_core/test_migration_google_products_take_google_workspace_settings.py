"""`bd4f29bd588b` copies Google Workspace's settings to Google's products.

`test_migration_parity.py` replays the chain into an empty database, so it
cannot see what the revision does to an existing deployment's settings. This
seeds a workspace's and an organization's setting on Google Workspace, and one
product's own setting, stops the chain one revision short, runs it, and reads
the settings it leaves.
"""

from __future__ import annotations

from sqlalchemy import text

from tests.switch_core.test_migration_operator_owns_tenant_zero import (
    _drop_fixture,
    _fixture_engine,
    _upgrade_to,
)

_PRE_MIGRATION_REVISION = "9d4e7f12b801"
_MIGRATION_UNDER_TEST = "bd4f29bd588b"
_TENANT_ZERO_ID = "00000000-0000-0000-0000-000000000000"
_PRODUCTS = {
    "google-drive",
    "google-docs",
    "google-sheets",
    "google-slides",
    "google-calendar",
}


async def test_each_product_without_its_own_setting_takes_google_workspaces(
    postgres_url: str,
) -> None:
    engine = await _fixture_engine(postgres_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            for statement in (
                "INSERT INTO users (id, name, email, role, password_hash, metadata) "
                "VALUES ('ada', 'Ada', 'ada@example.com', 'user', 'bcrypt-hash', NULL)",
                "INSERT INTO organizations (id, slug, name) "
                "VALUES ('acme', 'acme', 'Acme')",
                "INSERT INTO workspace_service_settings "
                "(tenant_id, service, enabled, updated_by) VALUES "
                f"('{_TENANT_ZERO_ID}', 'google-workspace', false, 'ada'), "
                f"('{_TENANT_ZERO_ID}', 'google-docs', true, 'ada'), "
                f"('{_TENANT_ZERO_ID}', 'github', true, 'ada')",
                "INSERT INTO organization_service_settings "
                "(organization_id, service, enabled, locked, updated_by) VALUES "
                "('acme', 'google-workspace', false, true, 'ada'), "
                "('acme', 'google-sheets', true, false, 'ada')",
            ):
                await connection.execute(text(statement))

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.connect() as connection:
            workspace = {
                row.service: row.enabled
                for row in await connection.execute(
                    text("SELECT service, enabled FROM workspace_service_settings")
                )
            }
            organization = {
                row.service: (row.enabled, row.locked)
                for row in await connection.execute(
                    text(
                        "SELECT service, enabled, locked "
                        "FROM organization_service_settings"
                    )
                )
            }
    finally:
        await engine.dispose()
        await _drop_fixture(postgres_url)

    # Docs keeps the workspace's own setting; the rest take Google Workspace's.
    assert workspace == {
        "google-workspace": False,
        "github": True,
        **dict.fromkeys(_PRODUCTS - {"google-docs"}, False),
        "google-docs": True,
    }
    assert organization == {
        "google-workspace": (False, True),
        **dict.fromkeys(_PRODUCTS - {"google-sheets"}, (False, True)),
        "google-sheets": (True, False),
    }

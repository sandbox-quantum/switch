"""`a00f9ddb7afb` deletes every key but a controller's and empties
`agents.api_key_id`.

`test_migration_parity.py` replays the chain into an empty database, so it
cannot see what the revision does to a deployment whose agents had keys. This
seeds a key of every type, an agent run with its own key and one placed on a
controller, stops the chain one revision short, runs it, and reads what is
left.
"""

from __future__ import annotations

import pytest
from alembic.config import Config
from sqlalchemy import text

from tests.switch_core.test_migration_drop_feature_flags_table import (
    _CORE,
    _script_directory,
)
from tests.switch_core.test_migration_operator_owns_tenant_zero import (
    _drop_fixture,
    _fixture_engine,
    _upgrade_to,
)

_MIGRATION_UNDER_TEST = "a00f9ddb7afb"
_PRE_MIGRATION_REVISION = (
    _script_directory(Config(str(_CORE / "alembic.ini")))
    .get_revision(_MIGRATION_UNDER_TEST)
    .down_revision
)
_TENANT_ZERO_ID = "00000000-0000-0000-0000-000000000000"


async def test_only_controller_keys_stay_and_agents_name_no_key(
    postgres_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    engine = await _fixture_engine(postgres_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users (id, name, email, role) "
                    "VALUES ('ada', 'Ada', 'ada@example.com', 'user')"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO api_keys (tenant_id, id, user_id, key_hash, "
                    "encrypted_key, label, type) VALUES "
                    "(:t, 'run-key', 'ada', 'h1', 'x', 'run', 'agent'), "
                    "(:t, 'placed-key', 'ada', 'h2', 'x', 'placed', 'agent'), "
                    "(:t, 'personal-key', 'ada', 'h3', 'x', 'mine', 'registration'), "
                    "(:t, 'shared-key', 'ada', 'h4', 'x', 'shared', 'bootstrap'), "
                    "(:t, 'old-key', 'ada', 'h5', 'x', 'old', 'retired'), "
                    "(:t, 'machine-key', 'ada', 'h6', '', 'machine', 'controller'), "
                    "(:t, 'code-key', 'ada', 'h7', '', 'code', "
                    "'controller_enrollment')"
                ),
                {"t": _TENANT_ZERO_ID},
            )
            await connection.execute(
                text(
                    "INSERT INTO agent_controllers (tenant_id, id, owner_id, name, "
                    "kind, api_key_id) "
                    "VALUES (:t, 'machine', 'ada', 'laptop', 'daemon', 'machine-key')"
                ),
                {"t": _TENANT_ZERO_ID},
            )
            await connection.execute(
                text(
                    "INSERT INTO clients (tenant_id, id, matrix_user_id, "
                    "display_name, type) VALUES "
                    "(:t, 'run-client', '@run:test', 'run', 'agent'), "
                    "(:t, 'placed-client', '@placed:test', 'placed', 'agent')"
                ),
                {"t": _TENANT_ZERO_ID},
            )
            await connection.execute(
                text(
                    "INSERT INTO agents (tenant_id, id, name, description, "
                    "agent_type, connector_type, integration_profile, client_id, "
                    "api_key_id, owner_id) VALUES "
                    "(:t, 'run', 'run', '', 'auto_session', 'claude-code', '{}', "
                    "'run-client', 'run-key', 'ada'), "
                    "(:t, 'placed', 'placed', '', 'auto_session', 'claude-code', "
                    "'{}', 'placed-client', 'placed-key', 'ada')"
                ),
                {"t": _TENANT_ZERO_ID},
            )
            await connection.execute(
                text(
                    "INSERT INTO agent_definitions (tenant_id, id, agent_id, "
                    "owner_id, controller_id, revision, desired_state, definition) "
                    "VALUES (:t, 'd1', 'placed', 'ada', 'machine', 1, 'running', "
                    "'{}')"
                ),
                {"t": _TENANT_ZERO_ID},
            )

        with caplog.at_level("WARNING", logger="alembic.runtime.migration"):
            async with engine.begin() as connection:
                await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.connect() as connection:
            keys = set(await connection.scalars(text("SELECT id FROM api_keys")))
            agents = {
                agent_id: key_id
                for agent_id, key_id in await connection.execute(
                    text("SELECT id, api_key_id FROM agents")
                )
            }
            slug = await connection.scalar(
                text("SELECT slug FROM tenants WHERE id = :t"),
                {"t": _TENANT_ZERO_ID},
            )

        assert keys == {"machine-key", "code-key"}
        assert agents == {"placed": None, "run": None}
        warnings = [r.getMessage() for r in caplog.records]
        assert any(f"Workspace {slug} has 1 agent(s)" in w for w in warnings)
    finally:
        await engine.dispose()
        await _drop_fixture(postgres_url)

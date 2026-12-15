"""`b1cd35fd8d20` records the channels bound before it as not owed the notice.

`test_migration_parity.py` replays the chain into an empty database, so it
cannot see what the revision does to channels a deployment already has. This
binds a channel, stops the chain one revision short, runs it, and checks the
bridge would tell that channel nothing while it still tells one bound after.
"""

from __future__ import annotations

from sqlalchemy import text

from tests.switch_core.test_migration_operator_owns_tenant_zero import (
    _drop_fixture,
    _fixture_engine,
    _upgrade_to,
)

_PRE_MIGRATION_REVISION = "f4b9c2e8a3d1"
_MIGRATION_UNDER_TEST = "b1cd35fd8d20"
_TENANT_ZERO_ID = "00000000-0000-0000-0000-000000000000"


def _bind(room_id: str, channel_id: str) -> str:
    return (
        "INSERT INTO rooms (id, tenant_id, matrix_room_id, name, description, bridge_id, "
        "external_channel_id, channel_type) "
        f"VALUES ('{room_id}', '{_TENANT_ZERO_ID}', '!{room_id}:test', '{room_id}', '', "
        f"'bridge', '{channel_id}', 'channel_public')"
    )


async def test_channels_bound_before_it_are_not_told_and_new_ones_are(
    postgres_url: str,
) -> None:
    engine = await _fixture_engine(postgres_url, _PRE_MIGRATION_REVISION)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO clients (id, tenant_id, matrix_user_id, display_name, type) "
                    f"VALUES ('bridge-client', '{_TENANT_ZERO_ID}', '@bridge:test', "
                    "'Bridge', 'bridge')"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO collaboration_bridges "
                    "(id, tenant_id, type, display_name, client_id, status) "
                    f"VALUES ('bridge', '{_TENANT_ZERO_ID}', 'slack', 'Slack', "
                    "'bridge-client', 'active')"
                )
            )
            await connection.execute(text(_bind("old-room", "C-OLD")))
            await connection.execute(text(_bind("told-room", "C-TOLD")))
            await connection.execute(
                text(
                    "INSERT INTO channel_connection_notices "
                    "(tenant_id, bridge_id, external_channel_id) "
                    f"VALUES ('{_TENANT_ZERO_ID}', 'bridge', 'C-TOLD')"
                )
            )

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.begin() as connection:
            await connection.execute(text(_bind("new-room", "C-NEW")))

        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT external_channel_id, predates_notice "
                    "FROM channel_connection_notices"
                )
            )
            recorded = {row.external_channel_id: row.predates_notice for row in rows}
    finally:
        await engine.dispose()
        await _drop_fixture(postgres_url)

    assert recorded == {"C-OLD": True, "C-TOLD": False}

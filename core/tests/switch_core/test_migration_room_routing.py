"""`3f7ef60b3c12` maps every room's older routing switches to one mode.

`test_migration_parity.py` replays the chain into an empty database, so it
cannot see what the revision does to existing rooms. This seeds a room for
every combination of `auto_route_on`, `follow_ups_off` and `main_agent_id`,
stops the chain one revision short, runs it, and checks each room's `routing`
against `legacy_routing_in`, which reads a room the migration has not
reached; then downgrades and checks `routing` is gone.
"""

from __future__ import annotations

import itertools
import json
import uuid
from typing import Any

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from sqlalchemy import Connection, text

from switch_core.decision.routing import RoomRouting, RoutingMode, legacy_routing_in
from tests.switch_core.test_migration_operator_owns_tenant_zero import (
    _CORE,
    _drop_fixture,
    _fixture_engine,
    _script_directory,
    _upgrade_to,
)

_PRE_MIGRATION_REVISION = "8e3f1a6c2d94"
_MIGRATION_UNDER_TEST = "3f7ef60b3c12"
_TENANT_ZERO_ID = "00000000-0000-0000-0000-000000000000"
_MISSING = object()


def _downgrade_to(revision: str) -> Any:
    def downgrade(connection: Connection) -> None:
        config = Config(str(_CORE / "alembic.ini"))
        script = _script_directory(config)

        def do_downgrade(current_revision: str, context: Any) -> Any:
            return script._downgrade_revs(revision, current_revision)

        with EnvironmentContext(config, script, fn=do_downgrade) as environment:
            environment.configure(connection=connection)
            with environment.begin_transaction():
                environment.run_migrations()

    return downgrade


def _fixtures() -> list[dict[str, Any] | None]:
    """Every combination of the three switches, a room with no metadata,
    and one that already has `routing`."""
    rooms: list[dict[str, Any] | None] = [None]
    for auto_route, follow_ups_off, main_agent in itertools.product(
        (_MISSING, True, False, "yes"),
        (_MISSING, True, False),
        (_MISSING, "agent-1", "", 7),
    ):
        metadata: dict[str, Any] = {"created_by_kind": "user"}
        for key, value in (
            ("auto_route_on", auto_route),
            ("follow_ups_off", follow_ups_off),
            ("main_agent_id", main_agent),
        ):
            if value is not _MISSING:
                metadata[key] = value
        rooms.append(metadata)
    rooms.append(
        {
            "routing": {"mode": "mentions_only", "agent_id": None},
            "auto_route_on": True,
        }
    )
    return rooms


async def test_every_combination_maps_to_the_mode_that_behaves_the_same(
    postgres_url: str,
) -> None:
    engine = await _fixture_engine(postgres_url, _PRE_MIGRATION_REVISION)
    fixtures = {uuid.uuid4().hex: metadata for metadata in _fixtures()}
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.begin() as connection:
            for room_id, metadata in fixtures.items():
                await connection.execute(
                    text(
                        "INSERT INTO rooms (id, tenant_id, matrix_room_id, name, "
                        "description, metadata) VALUES (:id, :tenant, :transport, "
                        "'room', 'd', CAST(:metadata AS JSONB))"
                    ),
                    {
                        "id": room_id,
                        "tenant": _TENANT_ZERO_ID,
                        "transport": f"!{room_id}:test",
                        "metadata": None if metadata is None else json.dumps(metadata),
                    },
                )
            await connection.execute(
                text(
                    "INSERT INTO decision_settings (tenant_id, backend) "
                    "VALUES (:tenant, 'none')"
                ),
                {"tenant": _TENANT_ZERO_ID},
            )

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade_to(_MIGRATION_UNDER_TEST))

        async with engine.connect() as connection:
            migrated = {
                row.id: row.metadata
                for row in await connection.execute(
                    text("SELECT id, metadata FROM rooms")
                )
            }
            settings = (
                await connection.execute(
                    text("SELECT backend, default_routing FROM decision_settings")
                )
            ).one()

        for room_id, before in fixtures.items():
            after = migrated[room_id]
            if before is None:
                assert after is None
                continue
            if "routing" in before:
                assert after == before
                continue
            expected = legacy_routing_in(before)
            older = {key: value for key, value in after.items() if key != "routing"}
            # The older keys are left as they were.
            assert older == before, room_id
            if expected is None:
                assert "routing" not in after, before
            else:
                assert after["routing"] == {
                    "mode": expected.mode.value,
                    "agent_id": expected.agent_id,
                }, before

        modes = {
            meta["routing"]["mode"]
            for meta in migrated.values()
            if meta is not None and "routing" in meta
        }
        assert modes == {"auto_route", "follow_ups", "mentions_only", "one_agent"}
        # An assigned agent wins over auto-route turned on.
        assert legacy_routing_in(
            {"main_agent_id": "agent-1", "auto_route_on": True}
        ) == RoomRouting(RoutingMode.ONE_AGENT, "agent-1")
        # A workspace's backend choice is untouched, and it has no default.
        assert settings.backend == "none"
        assert settings.default_routing is None

        async with engine.begin() as connection:
            # A row with only a default routing mode, as this release writes.
            await connection.execute(
                text(
                    "UPDATE decision_settings SET backend = NULL, "
                    "default_routing = 'mentions_only'"
                )
            )

        async with engine.begin() as connection:
            await connection.run_sync(_downgrade_to(_PRE_MIGRATION_REVISION))

        async with engine.connect() as connection:
            downgraded = {
                row.id: row.metadata
                for row in await connection.execute(
                    text("SELECT id, metadata FROM rooms")
                )
            }
            remaining = (
                await connection.execute(text("SELECT count(*) FROM decision_settings"))
            ).scalar_one()

        for room_id, before in fixtures.items():
            if before is not None and "routing" not in before:
                assert downgraded[room_id] == before
        assert remaining == 0
    finally:
        await engine.dispose()
        await _drop_fixture(postgres_url)

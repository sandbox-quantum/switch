"""The machine list's cursor at scale, under a late commit, after a provision
result, and the migration that adds it (`gateway/machine_cursor.py`).

Against Postgres: the cursor is Postgres's own transaction ids."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import event, insert, text, update

from switch_core.db.models import CloudMachine, MachineWorkspace, User
from switch_core.visibility.box_provision import (
    claim_provision,
    namespace_for,
    record_provision_result,
)
from switch_core.visibility.keyed_id import KeyedIdKind
from tests.switch_core.gateway.test_hosted_controller import (  # noqa: F401
    HEADERS,
    controller_app,
)
from tests.switch_core.gateway.test_hosted_provisioner import (  # noqa: F401
    KEY,
    _ask,
    provisioner_app,
)

ROUTE = "/hosted-controller/machines"
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "switch_core/migrations/versions/d7e3a9c2f5b1_cloud_machines_change_xid.py"
)


async def _get(client, since: str | None = None) -> dict:
    params = {} if since is None else {"since": since}
    response = await client.get(ROUTE, headers=HEADERS, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _ids(body: dict) -> set[str]:
    return {item["machine_id"] for item in body["machines"]}


async def test_ten_thousand_boxes_one_change_one_entry_in_constant_queries(
    controller_app,  # noqa: F811
) -> None:
    """With 10,000 boxes, a read after one change sends that one box, in no
    more statements than a read after none."""
    app = controller_app
    now = datetime.now(UTC)
    owners = [str(uuid4()) for _ in range(10_000)]
    ids = [str(uuid4()) for _ in owners]
    async with app.factory() as session:
        await session.execute(
            insert(User),
            [
                {
                    "id": o,
                    "name": "o",
                    "email": f"{o}@example.com",
                    "role": "user",
                    "password_hash": "x",
                }
                for o in owners
            ],
        )
        await session.execute(
            insert(CloudMachine),
            [
                {
                    "id": machine_id,
                    "owner_id": owner,
                    "backend": "box",
                    "state": "ready",
                    "desired_state": "stopped",
                    "stop_reason": "idle",
                    "revision": 1,
                    "active_at": now,
                    "created_at": now,
                    "updated_at": now,
                }
                for machine_id, owner in zip(ids, owners, strict=True)
            ],
        )
        await session.execute(
            insert(MachineWorkspace),
            [
                {"id": str(uuid4()), "machine_id": m, "owner_id": o, "created_at": now}
                for m, o in zip(ids, owners, strict=True)
            ],
        )
        await session.commit()
    start = await _get(app.client, "start")
    assert len(_ids(start)) >= 10_000
    statements: list[str] = []
    engine = app.factory.kw["bind"].sync_engine

    def count(_conn, _cursor, statement, *_args) -> None:  # type: ignore[no-untyped-def]
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        quiet = await _get(app.client, start["cursor"])
        assert quiet["delta"] is True and quiet["machines"] == []
        reads_when_quiet = len(statements)
        async with app.factory() as session:
            await session.execute(
                update(CloudMachine)
                .where(CloudMachine.id == ids[4321])
                .values(revision=2)
            )
            await session.commit()
        statements.clear()
        delta = await _get(app.client, start["cursor"])
        assert _ids(delta) == {ids[4321]}
        assert len(statements) <= reads_when_quiet + 2
    finally:
        event.remove(engine, "before_cursor_execute", count)


async def test_a_write_committed_after_the_read_is_in_the_next_delta(
    controller_app,  # noqa: F811
) -> None:
    """The writer's transaction is open across the read and commits after it,
    with nothing else committing in between."""
    app = controller_app
    machine_id = app.machine_id
    async with app.factory() as slow:
        await slow.execute(
            update(CloudMachine).where(CloudMachine.id == machine_id).values(revision=7)
        )
        await slow.flush()
        read = await _get(app.client, "start")
        [seen] = [m for m in read["machines"] if m["machine_id"] == machine_id]
        assert seen["revision"] != 7
        await slow.commit()
    delta = await _get(app.client, read["cursor"])
    assert [
        m["revision"] for m in delta["machines"] if m["machine_id"] == machine_id
    ] == [7]


async def test_a_provision_finished_sends_the_box_again_now_expected(
    provisioner_app,  # noqa: F811
) -> None:
    """`box_expected` turns true when the provisioner reports the box made,
    with no other write: recording the result touches the machine's row."""
    app = provisioner_app
    action = await _ask(app.factory, app.machine_id)
    first = await _get(app.client, "start")
    [item] = [m for m in first["machines"] if m["machine_id"] == app.machine_id]
    assert item["box_expected"] is False
    now = datetime.now(UTC)
    async with app.factory() as session:
        claimed = await claim_provision(session, now)
        assert claimed is not None
        await session.commit()
    async with app.factory() as session:
        await record_provision_result(
            session,
            action_id=action,
            result="done",
            namespace=namespace_for(KEY.keyed_id(KeyedIdKind.USER, app.owner.id)),
            failed_at=None,
            claim_token=claimed.claim_token,
            now=now,
        )
        await session.commit()
    delta = await _get(app.client, first["cursor"])
    [item] = [m for m in delta["machines"] if m["machine_id"] == app.machine_id]
    assert item["box_expected"] is True


def _load_migration():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("change_xid_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_migration_adds_the_column_without_rewriting_the_table(
    controller_app,  # noqa: F811
) -> None:
    """Adding `change_xid` changes only the catalog: the table keeps its file
    (a rewrite would give it a new one, under an exclusive lock), existing
    rows read the migration's own transaction id, and the trigger stamps the
    next write."""
    app = controller_app
    migration = _load_migration()
    engine = app.factory.kw["bind"]
    # One transaction, rolled back at the end, so the schema is left as it was
    # whatever happens.
    async with engine.connect() as conn, conn.begin() as outer:
        await conn.execute(text(migration.DROP_CHANGE_XID_TRIGGER))
        await conn.execute(text(migration.DROP_CHANGE_XID_FUNCTION))
        await conn.execute(text("ALTER TABLE cloud_machines DROP COLUMN change_xid"))
        before = await conn.scalar(
            text("SELECT relfilenode FROM pg_class WHERE relname = 'cloud_machines'")
        )

        def upgrade(sync_conn) -> None:  # type: ignore[no-untyped-def]
            with Operations.context(MigrationContext.configure(sync_conn)):
                migration.upgrade()

        await conn.run_sync(upgrade)
        after = await conn.scalar(
            text("SELECT relfilenode FROM pg_class WHERE relname = 'cloud_machines'")
        )
        assert after == before
        migrated_in = await conn.scalar(text("SELECT txid_current()"))
        assert (
            await conn.scalar(
                text("SELECT change_xid FROM cloud_machines WHERE id = :id"),
                {"id": app.machine_id},
            )
            == migrated_in
        )
        await conn.execute(
            update(CloudMachine)
            .where(CloudMachine.id == app.machine_id)
            .values(error=None)
        )
        assert await conn.scalar(
            text("SELECT change_xid FROM cloud_machines WHERE id = :id"),
            {"id": app.machine_id},
        ) == await conn.scalar(text("SELECT txid_current()"))
        await outer.rollback()

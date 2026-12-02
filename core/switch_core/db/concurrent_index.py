"""Build an index on a large table without blocking writes to it.

`migrations/env.py` runs an upgrade in one transaction, and a plain
`CREATE INDEX` there holds a `SHARE` lock on its table until the upgrade
commits: every insert, update and delete waits for the whole build. On a table
the size of `messages` that is minutes, during a rolling deploy whose older
pods are still serving, and a send waiting longer than the pool timeout fails.

`create_index_concurrently` builds it with `CREATE INDEX CONCURRENTLY` instead,
which takes a `SHARE UPDATE EXCLUSIVE` lock: writes go on while it builds. That
statement cannot run inside a transaction, so it runs in Alembic's autocommit
block, which commits what the upgrade has done so far, runs the build on its
own, and opens a new transaction for the rest. What came before it in the
upgrade is therefore committed even if something after it fails, and the
build itself cannot be rolled back: `downgrade` drops the index.

A concurrent build that fails part way (a lock wait past the migration
connection's `lock_timeout`, a duplicate under a unique index, a cancel) leaves
an `INVALID` index behind, which Postgres keeps up to date on every write and
never uses. So the build checks first: an invalid index of that name, left by
an earlier attempt, is dropped and built again; a valid one is a no-op (an
operator may have built it by hand ahead of the upgrade). A build that fails
drops what it left and raises `ConcurrentIndexFailed`, so the upgrade stops
loudly and a rerun starts clean.

The autocommit block commits the transaction Alembic began, so it needs
Alembic to have begun one, as `migrations/env.py` does. A caller that runs
revisions inside a transaction of its own (the tests that walk the chain on a
connection they opened) has nothing Alembic may commit: there the index is
built and dropped plainly, inside that transaction, which on those small
databases takes no time.

When a revision must use it: see `migrations/script.py.mako`.
"""

from __future__ import annotations

import logging
import re

from alembic import op
from sqlalchemy import text
from sqlalchemy.engine import Connection

logger = logging.getLogger(__name__)

_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


class ConcurrentIndexFailed(RuntimeError):
    """A concurrent index build failed; what it left behind was dropped."""


def create_index_concurrently(
    name: str,
    table: str,
    columns: str,
    *,
    unique: bool = False,
    where: str | None = None,
) -> None:
    """Build index `name` on `table` (`columns`, as written between the
    parentheses of `CREATE INDEX`) without blocking writes to the table, from
    a revision's `upgrade`. `where` makes it a partial index."""
    for identifier in (name, table):
        if not _NAME.match(identifier):
            raise ValueError(f"Not a plain lower-case identifier: {identifier!r}")
    definition = f"{name} ON {table} ({columns})" + (f" WHERE {where}" if where else "")
    kind = "UNIQUE INDEX" if unique else "INDEX"
    if _in_a_transaction_alembic_did_not_begin():
        op.execute(f"CREATE {kind} IF NOT EXISTS {definition}")
        return
    statement = f"CREATE {kind} CONCURRENTLY IF NOT EXISTS {definition}"
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        state = _index_state(connection, name)
        if state == "valid":
            return
        if state == "invalid":
            logger.warning(
                "Index %s was left invalid by an earlier build; dropping it and "
                "building it again",
                name,
            )
            _drop(connection, name)
        try:
            connection.execute(text(statement))
        except Exception as exc:
            left = _index_state(connection, name)
            if left is not None:
                _drop(connection, name)
            raise ConcurrentIndexFailed(
                f"Building index {name} on {table} concurrently failed "
                f"({type(exc).__name__}); "
                + (
                    "the invalid index it left was dropped, so running the "
                    "migration again starts clean"
                    if left is not None
                    else "it left nothing behind"
                )
            ) from exc
        if _index_state(connection, name) != "valid":
            _drop(connection, name)
            raise ConcurrentIndexFailed(
                f"Index {name} on {table} was built but is not valid; it was "
                "dropped, so running the migration again starts clean"
            )


def drop_index_concurrently(name: str) -> None:
    """Drop index `name` without blocking writes to its table, from a
    revision's `downgrade`."""
    if not _NAME.match(name):
        raise ValueError(f"Not a plain lower-case identifier: {name!r}")
    if _in_a_transaction_alembic_did_not_begin():
        op.execute(f"DROP INDEX IF EXISTS {name}")
        return
    with op.get_context().autocommit_block():
        _drop(op.get_bind(), name)


def _in_a_transaction_alembic_did_not_begin() -> bool:
    """Whether the revision is running inside a transaction that its caller
    began on the connection, not Alembic: one the autocommit block cannot
    commit (it refuses with an assertion)."""
    began_by_alembic = getattr(op.get_context(), "_transaction", None) is not None
    return op.get_bind().in_transaction() and not began_by_alembic


def _index_state(connection: Connection, name: str) -> str | None:
    """`valid`, `invalid`, or None when no index of that name is in the
    current schema."""
    valid = connection.execute(
        text(
            "SELECT i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = :name "
            "AND c.relnamespace = current_schema()::regnamespace"
        ),
        {"name": name},
    ).scalar_one_or_none()
    if valid is None:
        return None
    return "valid" if valid else "invalid"


def _drop(connection: Connection, name: str) -> None:
    connection.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))

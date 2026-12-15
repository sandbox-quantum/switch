"""cloud_machines.change_xid: the machine list's cursor

The box scaler can ask the hosted controller's machine list for only what
changed since its last read (`GET /hosted-controller/machines?since=…`). Each
row now carries `change_xid`, the transaction that last wrote it, set by a
trigger on every insert and update. See
`db/cloud_machine_changes_ddl.py` for why a transaction id rather than
`updated_at`.

Existing rows take this migration's own transaction id, so the first cursor
any reader gets is past them, and a reader without one gets the whole list.
Adding the column doesn't rewrite the table: `txid_current()` is a stable
function, so its value is worked out once and kept in the catalog for every
existing row (a test checks the table keeps its file). A volatile default
would rewrite every row under an exclusive lock.

No index on `change_xid`, on purpose. Every write changes it, so with an
index no update of a machine could be a heap-only (HOT) update: measured at
20,000 rows, single-row updates went from 99 to 218 microseconds and from
96% HOT to none, and every other index on the table took a new entry each
time. Without it the scaler's read of the changes is a scan of the table:
1.8 ms at 20,000 rows, once every few seconds.

The function and trigger DDL below are verbatim copies of
`switch_core/db/cloud_machine_changes_ddl.py` as it stood when this migration
was written, copied rather than imported so a later edit cannot change what
this revision means.

Expand only: a release from before this revision never reads the column, and
its writes are stamped by the default and the trigger.

Revision ID: d7e3a9c2f5b1
Revises: d5f1c3a8e204
Create Date: 2026-12-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7e3a9c2f5b1"
down_revision: str | None = "d5f1c3a8e204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

CREATE_CHANGE_XID_FUNCTION = """
CREATE OR REPLACE FUNCTION switch_cloud_machine_change_xid() RETURNS trigger AS $$
BEGIN
    NEW.change_xid := txid_current();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

CREATE_CHANGE_XID_TRIGGER = """
CREATE TRIGGER cloud_machines_change_xid
    BEFORE INSERT OR UPDATE ON cloud_machines
    FOR EACH ROW EXECUTE FUNCTION switch_cloud_machine_change_xid()
"""

DROP_CHANGE_XID_TRIGGER = (
    "DROP TRIGGER IF EXISTS cloud_machines_change_xid ON cloud_machines"
)
DROP_CHANGE_XID_FUNCTION = "DROP FUNCTION IF EXISTS switch_cloud_machine_change_xid()"


def upgrade() -> None:
    # `txid_current()` is stable, not volatile, so Postgres works the default
    # out once and keeps it in the catalog as the value of every existing row:
    # the table isn't rewritten (a test checks its file is the same after).
    op.add_column(
        "cloud_machines",
        sa.Column(
            "change_xid",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("txid_current()"),
        ),
    )
    op.execute(CREATE_CHANGE_XID_FUNCTION)
    op.execute(CREATE_CHANGE_XID_TRIGGER)


def downgrade() -> None:
    op.execute(DROP_CHANGE_XID_TRIGGER)
    op.execute(DROP_CHANGE_XID_FUNCTION)
    op.drop_column("cloud_machines", "change_xid")

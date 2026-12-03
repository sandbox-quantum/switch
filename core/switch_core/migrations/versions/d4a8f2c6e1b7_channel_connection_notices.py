"""channel connection notices: which channels have been told they are bridged

When a room is bound to an external channel, the bridge posts once into the
channel that AI agents can read it and Switch stores its messages. One row per
(bridge, channel) records that it has been said, so binding the channel again
or restarting does not say it twice.

Nothing is filled in: a channel already bound when this runs is told by its
bridge when the bridge next starts.

Marked `expand_only`: a new table, which a process from before it never
reads, so a rolling deploy can run old and new side by side.

The row-level-security DDL is a verbatim copy of `switch_core/db/rls_ddl.py`
as it stood when this migration was written, copied rather than imported for
the reason `265ed188ad6f` gives.

Revision ID: d4a8f2c6e1b7
Revises: d2f7a3c9e5b1
Create Date: 2026-12-03 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4a8f2c6e1b7"
down_revision: str | Sequence[str] | None = "d2f7a3c9e5b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

REQUIRE_TENANT_FUNCTION_NAME = "require_tenant_id"
POLICY_NAME = "tenant_isolation"
TABLE = "channel_connection_notices"
_PREDICATE = f'"tenant_id" = (SELECT {REQUIRE_TENANT_FUNCTION_NAME}())'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("bridge_id", sa.Text(), nullable=False),
        sa.Column("external_channel_id", sa.Text(), nullable=False),
        sa.Column(
            "posted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("bridge_id", "external_channel_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_channel_connection_notices_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "bridge_id"],
            ["collaboration_bridges.tenant_id", "collaboration_bridges.id"],
            name="fk_channel_connection_notices_bridge",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_channel_connection_notices_tenant_id", TABLE, ["tenant_id"])
    op.execute(f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY')
    op.execute(
        f'CREATE POLICY {POLICY_NAME} ON "{TABLE}"\n'
        f"    FOR ALL\n"
        f"    USING ({_PREDICATE})\n"
        f"    WITH CHECK ({_PREDICATE})"
    )


def downgrade() -> None:
    op.execute(f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"')
    op.drop_index("ix_channel_connection_notices_tenant_id", table_name=TABLE)
    op.drop_table(TABLE)

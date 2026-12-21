"""wake_deliveries: messages held for an agent whose cloud device is waking

A message to an agent on a Switch Cloud box that is asleep, starting or
reconnecting wakes the box and is held as the agent's own event until the
box's controller attaches the agent. One row per such message says it is
owed, so it is delivered once the agent is back, across a Core restart and on
whichever Core process holds the controller's stream, and so the room is told
when the agent never takes it. Scoped to its workspace like `agent_events`,
and gone with its agent, its room or the person who asked.

It also installs the twenty-eighth lookup in the exemption from row-level
security (`tenants_with_wake_deliveries_open`), so the sweep binds only the
workspaces with a held message. See `db/tenant_lookup.py` for what it
discloses. Its DDL below is a verbatim copy of `switch_core/db/tenant_lookup.py`
as it stood when this migration was written, copied rather than imported so a
later edit cannot change what this revision means.

Expand only: a new table and a function a release from before this revision
never names.

Revision ID: e9a4c7d21b58
Revises: 3b7e1c9a5d24
Create Date: 2026-12-18 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e9a4c7d21b58"
down_revision: str | Sequence[str] | None = "3b7e1c9a5d24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

_POLICY = (
    "CREATE POLICY tenant_isolation ON {table} FOR ALL "
    "USING (tenant_id = (SELECT require_tenant_id())) "
    "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
)

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANTS_WITH_WAKE_DELIVERIES_OPEN = f"""CREATE OR REPLACE FUNCTION tenants_with_wake_deliveries_open()
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM wake_deliveries WHERE state IN ('pending', 'delivered', 'notifying') ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_WAKE_DELIVERIES_OPEN = (
    "DROP FUNCTION IF EXISTS tenants_with_wake_deliveries_open()"
)


def upgrade() -> None:
    op.create_table(
        "wake_deliveries",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("room_id", sa.Text(), nullable=False),
        sa.Column("message_key", sa.Text(), nullable=False),
        sa.Column("room_seq", sa.BigInteger(), nullable=False),
        sa.Column("reply_thread_root", sa.Text(), nullable=True),
        sa.Column("sender_client_id", sa.Text(), nullable=True),
        sa.Column(
            "sender_user_id",
            sa.Text(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("controller_id", sa.Text(), nullable=False),
        sa.Column("machine_id", sa.Text(), nullable=True),
        sa.Column("cause", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("delivered_seq", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_wake_deliveries_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="fk_wake_deliveries_agent",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "room_id"],
            ["rooms.tenant_id", "rooms.id"],
            name="fk_wake_deliveries_room",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "tenant_id", "agent_id", "room_id", "message_key", name="uq_wake_deliveries"
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'delivered', 'notifying', 'done', 'expired', 'cancelled')",
            name="ck_wake_deliveries_state",
        ),
    )
    op.create_index(
        "ix_wake_deliveries_open",
        "wake_deliveries",
        ["tenant_id", "agent_id", "created_at"],
        postgresql_where=sa.text("state IN ('pending', 'delivered', 'notifying')"),
    )
    # What a room's or a person's deletion cascades by: the agent's is the
    # unique constraint's leading columns.
    op.create_index(
        "ix_wake_deliveries_room", "wake_deliveries", ["tenant_id", "room_id"]
    )
    op.create_index(
        "ix_wake_deliveries_sender_user", "wake_deliveries", ["sender_user_id"]
    )
    op.execute("ALTER TABLE wake_deliveries ENABLE ROW LEVEL SECURITY")
    op.execute(_POLICY.format(table="wake_deliveries"))
    op.execute(CREATE_TENANTS_WITH_WAKE_DELIVERIES_OPEN)


def downgrade() -> None:
    op.execute(DROP_TENANTS_WITH_WAKE_DELIVERIES_OPEN)
    op.drop_index("ix_wake_deliveries_sender_user", table_name="wake_deliveries")
    op.drop_index("ix_wake_deliveries_room", table_name="wake_deliveries")
    op.drop_index("ix_wake_deliveries_open", table_name="wake_deliveries")
    op.drop_table("wake_deliveries")

"""messaging link flows, link leases and adapter state: linking a Signal account

Four additions, for messaging accounts Switch joins as a linked device of the
phone that holds them (Signal), where there is no bot to install:

- `collaboration_bridges.adapter_state`: what an adapter keeps between runs
  (a stream position, a confirmation it waits for), apart from the
  connection config an admin edits. Written only while the process that
  writes it holds the bridge, and never by an edit.
- `messaging_link_flows`: one link in progress or ended, per workspace, with
  the address its code shows and an own daemon's secret keyring-encrypted.
  A partial unique index allows one flow waiting per workspace and platform.
- `messaging_link_leases`: which link holds each daemon now, one at a time.
  Global, carrying no tenant and no policy (`db/rls_ddl.py`, GLOBAL_TABLES):
  one daemon serves every workspace.
- A partial unique index on `messaging_installs`: one active Signal install
  per workspace.

The `tenant_isolation` policy on `messaging_link_flows` is written out below
rather than inherited, because `265ed188ad6f` installed the policies as they
stood then and a table added afterwards has to bring its own. That DDL is a
verbatim copy of `switch_core/db/rls_ddl.py` as it stood when this migration
was written.

Expand only: a release from before this revision never reads the new column
or tables, and makes no Signal install for the new index to refuse.

Revision ID: 1eb3bbe76fe1
Revises: 82b2eb7cd84f
Create Date: 2026-12-14 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "1eb3bbe76fe1"
down_revision: str | None = "82b2eb7cd84f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

FLOWS = "messaging_link_flows"
LEASES = "messaging_link_leases"
POLICY_NAME = "tenant_isolation"

ENABLE_RLS = f'ALTER TABLE "{FLOWS}" ENABLE ROW LEVEL SECURITY'

CREATE_POLICY = f"""CREATE POLICY {POLICY_NAME} ON "{FLOWS}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""

DROP_POLICY = f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{FLOWS}"'


def upgrade() -> None:
    op.add_column(
        "collaboration_bridges",
        sa.Column("adapter_state", postgresql.JSONB(), nullable=True),
    )

    op.create_index(
        "uq_messaging_installs_one_signal_per_tenant",
        "messaging_installs",
        ["tenant_id", "platform"],
        unique=True,
        postgresql_where=sa.text("platform = 'signal' AND status = 'active'"),
    )

    op.create_table(
        FLOWS,
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_messaging_link_flows_tenant"),
            nullable=False,
        ),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column(
            "created_by_user_id",
            sa.Text(),
            sa.ForeignKey(
                "users.id",
                name="fk_messaging_link_flows_created_by",
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("encrypted_link_uri", sa.Text(), nullable=True),
        sa.Column("encrypted_own_daemon", sa.Text(), nullable=True),
        sa.Column("account_aci", sa.Text(), nullable=True),
        sa.Column("account_number", sa.Text(), nullable=True),
        sa.Column("bridge_id", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "heartbeat_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "mode IN ('official', 'own')", name="ck_messaging_link_flows_mode"
        ),
        sa.CheckConstraint(
            "status IN ('waiting_for_scan', 'linked', 'failed', 'expired', "
            "'cancelled')",
            name="ck_messaging_link_flows_status",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "bridge_id"],
            ["collaboration_bridges.tenant_id", "collaboration_bridges.id"],
            name="fk_messaging_link_flows_bridge",
            ondelete="SET NULL (bridge_id)",
        ),
    )
    op.create_index(
        "ix_messaging_link_flows_tenant_id", FLOWS, ["tenant_id", "created_at"]
    )
    op.create_index(
        "uq_messaging_link_flows_one_pending",
        FLOWS,
        ["tenant_id", "platform"],
        unique=True,
        postgresql_where=sa.text("status = 'waiting_for_scan'"),
    )
    op.execute(ENABLE_RLS)
    op.execute(CREATE_POLICY)

    op.create_table(
        LEASES,
        sa.Column("daemon", sa.Text(), nullable=False),
        sa.Column("flow_id", sa.Text(), nullable=False),
        sa.Column("holder", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("daemon"),
    )


def downgrade() -> None:
    op.drop_table(LEASES)
    op.execute(DROP_POLICY)
    op.drop_index("uq_messaging_link_flows_one_pending", table_name=FLOWS)
    op.drop_index("ix_messaging_link_flows_tenant_id", table_name=FLOWS)
    op.drop_table(FLOWS)
    op.drop_index(
        "uq_messaging_installs_one_signal_per_tenant", table_name="messaging_installs"
    )
    op.drop_column("collaboration_bridges", "adapter_state")

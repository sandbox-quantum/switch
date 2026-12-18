"""messaging link flows, link leases and adapter state: linking a Signal account

Additions for messaging accounts Switch joins as a linked device of the
phone that holds them (Signal), where there is no bot to install:

- `collaboration_bridges.adapter_state`: what an adapter keeps between runs
  (a stream position, a confirmation it waits for), apart from the
  connection config an admin edits. Written only while the process that
  writes it holds the bridge, and never by an edit.
- `messaging_link_flows`: one link in progress or ended, per workspace. It
  keeps neither the address its code shows nor an own daemon's secret. A
  partial unique index allows one flow waiting per workspace and platform.
- `messaging_link_leases`: which link holds each daemon now, one at a time.
  Global, carrying no policy (`db/rls_ddl.py`, GLOBAL_TABLES): one daemon
  serves every workspace.
- `messaging_daemon_upkeep` and `messaging_daemon_accounts`: what the shared
  daemon's upkeep keeps between passes, whichever process runs it, and which
  accounts on the daemon a link of Switch's made, or Switch ended without
  the daemon deleting them, kept apart from any workspace. Global for the
  same reason.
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
Revises: a4d8e2f19c3b
Create Date: 2026-12-14 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "1eb3bbe76fe1"
down_revision: str | None = "a4d8e2f19c3b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

FLOWS = "messaging_link_flows"
LEASES = "messaging_link_leases"
UPKEEP = "messaging_daemon_upkeep"
ACCOUNTS = "messaging_daemon_accounts"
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
        sa.Column("account_aci", sa.Text(), nullable=True),
        sa.Column("account_number", sa.Text(), nullable=True),
        sa.Column("bridge_id", sa.Text(), nullable=True),
        sa.Column("bridged_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.Column("flow_tenant_id", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("daemon"),
    )

    op.create_table(
        UPKEEP,
        sa.Column("daemon", sa.Text(), nullable=False),
        sa.Column("listed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sweep_wanted_until", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("daemon"),
    )

    op.create_table(
        ACCOUNTS,
        sa.Column("daemon", sa.Text(), nullable=False),
        sa.Column("aci", sa.Text(), nullable=False),
        sa.Column("listed_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("appeared_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("missing_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delete_on_sight_since", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("daemon", "aci"),
    )


def downgrade() -> None:
    op.drop_table(ACCOUNTS)
    op.drop_table(UPKEEP)
    op.drop_table(LEASES)
    op.execute(DROP_POLICY)
    op.drop_index("uq_messaging_link_flows_one_pending", table_name=FLOWS)
    op.drop_index("ix_messaging_link_flows_tenant_id", table_name=FLOWS)
    op.drop_table(FLOWS)
    op.drop_index(
        "uq_messaging_installs_one_signal_per_tenant", table_name="messaging_installs"
    )
    op.drop_column("collaboration_bridges", "adapter_state")

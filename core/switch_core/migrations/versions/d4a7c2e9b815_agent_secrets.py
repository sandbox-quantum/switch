"""agent secrets: a person's own secrets, sealed per machine for one agent

`agent_secrets` names a person's secret and holds no value.
`agent_secret_grants` gives one to one agent on one machine: the value sealed
to that machine's key, and the scope sealed with it, kept verbatim.
`agent_secret_deliveries` records which session a machine delivered one into,
with no foreign keys so it outlives what it names.

The `tenant_isolation` policies are written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. The DDL is a verbatim copy of
`switch_core/db/rls_ddl.py` as it stood when this migration was written.

Expand only: a release from before this revision never reads the new tables.

Revision ID: d4a7c2e9b815
Revises: c7d2e9a4f816
Create Date: 2026-12-10 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4a7c2e9b815"
down_revision: str | None = "c7d2e9a4f816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLES = ("agent_secrets", "agent_secret_grants", "agent_secret_deliveries")
POLICY_NAME = "tenant_isolation"


def _enable_rls(table: str) -> str:
    return f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'


def _create_policy(table: str) -> str:
    return f"""CREATE POLICY {POLICY_NAME} ON "{table}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""


def _drop_policy(table: str) -> str:
    return f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{table}"'


def _tenant(table: str) -> sa.Column:
    return sa.Column(
        "tenant_id",
        sa.Text(),
        sa.ForeignKey("tenants.id", name=f"fk_{table}_tenant"),
        nullable=False,
    )


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "agent_secrets",
        _tenant("agent_secrets"),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column(
            "owner_user_id",
            sa.Text(),
            sa.ForeignKey(
                "users.id", name="fk_agent_secrets_owner", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.UniqueConstraint(
            "tenant_id", "owner_user_id", "name", name="uq_agent_secrets_owner_name"
        ),
    )
    op.execute(
        "CREATE SEQUENCE agent_secret_grant_revision AS integer"
        " START WITH 1 MINVALUE 1 MAXVALUE 2147483647 NO CYCLE"
    )
    op.create_table(
        "agent_secret_grants",
        _tenant("agent_secret_grants"),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("secret_id", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("controller_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("delivery", sa.Text(), nullable=False),
        sa.Column("scope", postgresql.JSONB(), nullable=False),
        sa.Column("sealed", postgresql.JSONB(), nullable=False),
        sa.Column(
            "revision",
            sa.Integer(),
            server_default=sa.text("nextval('agent_secret_grant_revision')"),
            nullable=False,
        ),
        sa.Column(
            "granted_by",
            sa.Text(),
            sa.ForeignKey(
                "users.id",
                name="fk_agent_secret_grants_granted_by",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.UniqueConstraint(
            "tenant_id", "agent_id", "secret_id", name="uq_agent_secret_grants_agent"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "secret_id"],
            ["agent_secrets.tenant_id", "agent_secrets.id"],
            name="fk_agent_secret_grants_secret",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="fk_agent_secret_grants_agent",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "controller_id"],
            ["agent_controllers.tenant_id", "agent_controllers.id"],
            name="fk_agent_secret_grants_controller",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "delivery IN ('env', 'file', 'hidden')",
            name="ck_agent_secret_grants_delivery",
        ),
    )
    op.create_index(
        "ix_agent_secret_grants_secret",
        "agent_secret_grants",
        ["tenant_id", "secret_id"],
    )
    op.create_index(
        "ix_agent_secret_grants_controller",
        "agent_secret_grants",
        ["tenant_id", "controller_id"],
    )
    op.create_index(
        "uq_agent_secret_grants_agent_name",
        "agent_secret_grants",
        ["tenant_id", "agent_id", sa.text("lower(name)")],
        unique=True,
    )
    op.create_table(
        "agent_secret_deliveries",
        _tenant("agent_secret_deliveries"),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("owner_user_id", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("controller_id", sa.Text(), nullable=False),
        sa.Column("secret_id", sa.Text(), nullable=False),
        sa.Column("secret_name", sa.Text(), nullable=False),
        sa.Column("grant_revision", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        _timestamp("delivered_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
    )
    op.create_index(
        "ix_agent_secret_deliveries_owner",
        "agent_secret_deliveries",
        ["tenant_id", "owner_user_id", "delivered_at"],
    )
    op.create_index(
        "ix_agent_secret_deliveries_delivered_at",
        "agent_secret_deliveries",
        ["tenant_id", "delivered_at"],
    )
    for table in TABLES:
        op.execute(_enable_rls(table))
        op.execute(_create_policy(table))


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(_drop_policy(table))
        op.drop_table(table)
    op.execute("DROP SEQUENCE IF EXISTS agent_secret_grant_revision")

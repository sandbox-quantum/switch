"""Skills Library Phase 2 PR 3: daily skill load usage rollups.

Revision ID: c7e4a2b91f38
Revises: f8b3c5d0a217
Create Date: 2026-04-21 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e4a2b91f38"
down_revision: str | Sequence[str] | None = "f8b3c5d0a217"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.create_table(
        "skill_usage_daily",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("skill_id", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("delivery_route", sa.Text(), nullable=False),
        sa.Column(
            "load_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "skill_id",
            "agent_id",
            "usage_date",
            "delivery_route",
            name="pk_skill_usage_daily",
        ),
        sa.CheckConstraint(
            "delivery_route IN ('mcp_read_skill', 'native_claude', 'native_opencode')",
            name="ck_skill_usage_daily_delivery_route",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_skill_usage_daily_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "skill_id"],
            ["user_skills.tenant_id", "user_skills.id"],
            name="fk_skill_usage_daily_skill",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="fk_skill_usage_daily_agent",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_skill_usage_daily_tenant_skill_date",
        "skill_usage_daily",
        ["tenant_id", "skill_id", "usage_date"],
    )
    op.create_index(
        "ix_skill_usage_daily_tenant_agent_date",
        "skill_usage_daily",
        ["tenant_id", "agent_id", "usage_date"],
    )

    op.execute('ALTER TABLE "skill_usage_daily" ENABLE ROW LEVEL SECURITY')
    op.execute(
        'CREATE POLICY tenant_isolation ON "skill_usage_daily" '
        "FOR ALL "
        'USING ("tenant_id" = (SELECT require_tenant_id())) '
        'WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))'
    )


def downgrade() -> None:
    op.execute('DROP POLICY IF EXISTS tenant_isolation ON "skill_usage_daily"')
    op.execute('ALTER TABLE "skill_usage_daily" DISABLE ROW LEVEL SECURITY')
    op.drop_index(
        "ix_skill_usage_daily_tenant_agent_date", table_name="skill_usage_daily"
    )
    op.drop_index(
        "ix_skill_usage_daily_tenant_skill_date", table_name="skill_usage_daily"
    )
    op.drop_table("skill_usage_daily")

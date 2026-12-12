"""Add expand-only `skill_usage_daily` table for per-(skill, agent, day, route) load counts.

Marked `expand_only`: creates a brand-new tenant-scoped table with RLS and
composite foreign keys to `user_skills` and `agents` (both `ON DELETE CASCADE`).
"""

import sqlalchemy as sa
from alembic import op

revision = "f3a7b4c8d921"
down_revision = "e2f6a3b9c410"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.create_table(
        "skill_usage_daily",
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_skill_usage_daily_tenant"),
            primary_key=True,
        ),
        sa.Column("skill_id", sa.Text(), primary_key=True),
        sa.Column("agent_id", sa.Text(), primary_key=True),
        sa.Column("usage_date", sa.Date(), primary_key=True),
        sa.Column("delivery_route", sa.Text(), primary_key=True),
        sa.Column("load_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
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
        "ix_skill_usage_daily_tenant_id",
        "skill_usage_daily",
        ["tenant_id"],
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
    op.execute("ALTER TABLE skill_usage_daily ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON skill_usage_daily FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )


def downgrade() -> None:
    op.drop_table("skill_usage_daily")

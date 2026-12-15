"""Admin controls on skill sharing: the workspace switch, and removal notices.

Marked `expand_only`: one column with a server default, one index and one new
table, so a pod that does not know them keeps working as before.

`tenants.members_can_share_skills` is the workspace's "Members can share
skills" setting; with it off, skills other people share are hidden when read,
and no row changes. `ix_user_skills_tenant_kept_from` finds the kept copies of
a skill when a workspace admin removes it. `skill_removal_notices` tells the
people a removed skill came off what happened to it, since its rows are gone.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b7c3e9d14a62"
down_revision = "eae2e4bde917"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column(
            "members_can_share_skills",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
    op.create_index(
        "ix_user_skills_tenant_kept_from",
        "user_skills",
        ["tenant_id", "kept_from_skill_id"],
        postgresql_where=sa.text("kept_from_skill_id IS NOT NULL"),
    )
    op.create_table(
        "skill_removal_notices",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_skill_removal_notices_tenant"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey(
                "users.id",
                name="fk_skill_removal_notices_user",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("skill_id", sa.Text(), nullable=False),
        sa.Column("skill_title", sa.Text(), nullable=False),
        sa.Column("skill_slug", sa.Text(), nullable=False),
        sa.Column("was_owner", sa.Boolean(), nullable=False),
        sa.Column(
            "agents",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "removed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "user_id",
            "skill_id",
            name="uq_skill_removal_notices_tenant_user_skill",
        ),
    )
    op.create_index(
        "ix_skill_removal_notices_tenant_user",
        "skill_removal_notices",
        ["tenant_id", "user_id"],
    )
    op.execute("ALTER TABLE skill_removal_notices ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON skill_removal_notices FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )


def downgrade() -> None:
    op.drop_table("skill_removal_notices")
    op.drop_index("ix_user_skills_tenant_kept_from", table_name="user_skills")
    op.drop_column("tenants", "members_can_share_skills")

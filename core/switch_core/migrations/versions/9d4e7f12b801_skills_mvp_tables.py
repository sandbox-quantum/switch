"""Add expand-only MVP Library skill tables (`user_skills`, `agent_user_skills`, `skill_blobs`, `skill_files`).

Marked `expand_only`: creates four new tables and leaves the unused legacy
`skills`, `agent_skills`, and `room_skills` tables in place so older pods on
Switch Cloud continue to serve and can roll back without a downgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "9d4e7f12b801"
down_revision = "c7d2e9a4f816"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.create_table(
        "user_skills",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("owner_id", sa.Text(), sa.ForeignKey("users.id"), nullable=False),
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
        sa.UniqueConstraint("id", "tenant_id", name="uq_user_skills_id_tenant"),
        sa.UniqueConstraint(
            "tenant_id", "owner_id", "slug", name="uq_user_skills_tenant_owner_slug"
        ),
    )
    op.create_index("ix_user_skills_tenant_id", "user_skills", ["tenant_id"])
    op.execute("ALTER TABLE user_skills ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON user_skills FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )

    op.create_table(
        "agent_user_skills",
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_agent_user_skills_tenant"),
            nullable=False,
        ),
        sa.Column("agent_id", sa.Text(), primary_key=True),
        sa.Column("skill_id", sa.Text(), primary_key=True),
        sa.Column(
            "attached_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="fk_agent_user_skills_agent",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "skill_id"],
            ["user_skills.tenant_id", "user_skills.id"],
            name="fk_agent_user_skills_skill",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_agent_user_skills_tenant_id", "agent_user_skills", ["tenant_id"]
    )
    op.create_index("ix_agent_user_skills_skill_id", "agent_user_skills", ["skill_id"])
    op.execute("ALTER TABLE agent_user_skills ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON agent_user_skills FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )

    op.create_table(
        "skill_blobs",
        sa.Column(
            "tenant_id", sa.Text(), sa.ForeignKey("tenants.id"), primary_key=True
        ),
        sa.Column("content_sha256", sa.Text(), primary_key=True),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_skill_blobs_tenant_id", "skill_blobs", ["tenant_id"])
    op.execute("ALTER TABLE skill_blobs ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON skill_blobs FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )

    op.create_table(
        "skill_files",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("skill_id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "content_type",
            sa.Text(),
            nullable=False,
            server_default="text/markdown; charset=utf-8",
        ),
        sa.Column("content_sha256", sa.Text(), nullable=False),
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
        sa.UniqueConstraint("skill_id", "path", name="uq_skill_files_skill_path"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "skill_id"],
            ["user_skills.tenant_id", "user_skills.id"],
            name="fk_skill_files_skill",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "content_sha256"],
            ["skill_blobs.tenant_id", "skill_blobs.content_sha256"],
            name="fk_skill_files_blob",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_skill_files_tenant_id", "skill_files", ["tenant_id"])
    op.create_index("ix_skill_files_skill_id", "skill_files", ["skill_id"])
    op.create_index(
        "ix_skill_files_tenant_sha256", "skill_files", ["tenant_id", "content_sha256"]
    )
    op.execute("ALTER TABLE skill_files ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON skill_files FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )


def downgrade() -> None:
    op.drop_table("skill_files")
    op.drop_table("skill_blobs")
    op.drop_table("agent_user_skills")
    op.drop_table("user_skills")

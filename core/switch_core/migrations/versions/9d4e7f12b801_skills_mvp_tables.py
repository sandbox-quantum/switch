"""Replace unused skill tables with MVP Library skills and agent_skills."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "9d4e7f12b801"
down_revision = "c7d2e9a4f816"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("room_skills")
    op.drop_table("agent_skills")
    op.drop_table("skills")

    op.create_table(
        "skills",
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
        sa.UniqueConstraint("id", "tenant_id", name="uq_skills_id_tenant"),
        sa.UniqueConstraint(
            "tenant_id", "owner_id", "slug", name="uq_skills_tenant_owner_slug"
        ),
    )
    op.create_index("ix_skills_tenant_id", "skills", ["tenant_id"])
    op.execute("ALTER TABLE skills ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON skills FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )

    op.create_table(
        "agent_skills",
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_agent_skills_tenant"),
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
            name="fk_agent_skills_agent",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "skill_id"],
            ["skills.tenant_id", "skills.id"],
            name="fk_agent_skills_skill",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_agent_skills_tenant_id", "agent_skills", ["tenant_id"])
    op.create_index("ix_agent_skills_skill_id", "agent_skills", ["skill_id"])
    op.execute("ALTER TABLE agent_skills ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON agent_skills FOR ALL "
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
            ["skills.tenant_id", "skills.id"],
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
    op.drop_table("agent_skills")
    op.drop_table("skills")

    op.create_table(
        "skills",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("visibility", sa.Text(), nullable=False),
        sa.Column("owner_agent_id", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Text(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("package_uri", sa.Text(), nullable=False),
        sa.Column("metadata", postgresql.JSONB(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("id", "tenant_id", name="uq_skills_id_tenant"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "owner_agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="fk_skills_owner_agent",
        ),
    )
    op.create_index("ix_skills_tenant_id", "skills", ["tenant_id"])

    op.create_table(
        "agent_skills",
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_agent_skills_tenant"),
            nullable=False,
        ),
        sa.Column("agent_id", sa.Text(), primary_key=True),
        sa.Column("skill_id", sa.Text(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "agent_id"],
            ["agents.tenant_id", "agents.id"],
            name="fk_agent_skills_agent",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "skill_id"],
            ["skills.tenant_id", "skills.id"],
            name="fk_agent_skills_skill",
        ),
    )
    op.create_index("ix_agent_skills_tenant_id", "agent_skills", ["tenant_id"])

    op.create_table(
        "room_skills",
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_room_skills_tenant"),
            nullable=False,
        ),
        sa.Column("room_id", sa.Text(), primary_key=True),
        sa.Column("skill_id", sa.Text(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "room_id"],
            ["rooms.tenant_id", "rooms.id"],
            name="fk_room_skills_room",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "skill_id"],
            ["skills.tenant_id", "skills.id"],
            name="fk_room_skills_skill",
        ),
    )
    op.create_index("ix_room_skills_tenant_id", "room_skills", ["tenant_id"])

    for table in ("skills", "agent_skills", "room_skills"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} FOR ALL "
            "USING (tenant_id = (SELECT require_tenant_id())) "
            "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
        )

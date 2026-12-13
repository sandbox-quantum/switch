"""Skills Phase 2 PR 2: agent provenance and template skill tracking columns.

Marked `expand_only`: adds nullable columns and a default-false boolean column
on `user_skills`, plus a partial unique index for template skill reuse. Older
pods keep serving unchanged during rolling deploys and rollbacks.
"""

import sqlalchemy as sa
from alembic import op

revision = "e7a2b4c9f106"
down_revision = "d5f1c3a8e204"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "user_skills",
        sa.Column(
            "saved_by_agent_id",
            sa.Text(),
            sa.ForeignKey("agents.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    # Plain Text with no FK: official templates (`official:<slug>`) do not live in `templates`.
    op.add_column(
        "user_skills",
        sa.Column("template_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "user_skills",
        sa.Column("template_skill_key", sa.Text(), nullable=True),
    )
    op.add_column(
        "user_skills",
        sa.Column("template_content_sha256", sa.Text(), nullable=True),
    )
    op.add_column(
        "user_skills",
        sa.Column(
            "template_update_available",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_index(
        "uq_user_skills_tenant_owner_template_key",
        "user_skills",
        ["tenant_id", "owner_id", "template_id", "template_skill_key"],
        unique=True,
        postgresql_where=sa.text("template_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_user_skills_tenant_owner_template_key",
        table_name="user_skills",
    )
    op.drop_column("user_skills", "template_update_available")
    op.drop_column("user_skills", "template_content_sha256")
    op.drop_column("user_skills", "template_skill_key")
    op.drop_column("user_skills", "template_id")
    op.drop_column("user_skills", "saved_by_agent_id")

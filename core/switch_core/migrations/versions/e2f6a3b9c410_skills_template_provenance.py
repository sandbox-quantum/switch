"""Add nullable template provenance columns, partial unique index, and tenant-scoped agent FK on `user_skills`.

Marked `expand_only`: adds nullable `template_id` (plain Text, no FK so
`official:` templates work), `template_skill_key`, and `template_content_sha256`
columns plus a partial unique index `(tenant_id, owner_id, template_id,
template_skill_key) WHERE template_id IS NOT NULL`, and replaces the single-column
`user_skills_saved_by_agent_id_fkey` foreign key with the tenant-scoped composite
`fk_user_skills_saved_by_agent` (`(tenant_id, saved_by_agent_id) -> agents(tenant_id, id)`).
"""

import sqlalchemy as sa
from alembic import op

revision = "e2f6a3b9c410"
down_revision = "d1e5f2a8b309"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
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
    op.create_index(
        "uq_user_skills_tenant_owner_template_key",
        "user_skills",
        ["tenant_id", "owner_id", "template_id", "template_skill_key"],
        unique=True,
        postgresql_where=sa.text("template_id IS NOT NULL"),
    )
    op.drop_constraint(
        "user_skills_saved_by_agent_id_fkey",
        "user_skills",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_user_skills_saved_by_agent",
        "user_skills",
        "agents",
        ["tenant_id", "saved_by_agent_id"],
        ["tenant_id", "id"],
        ondelete="SET NULL (saved_by_agent_id)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_user_skills_saved_by_agent",
        "user_skills",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "user_skills_saved_by_agent_id_fkey",
        "user_skills",
        "agents",
        ["saved_by_agent_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_index(
        "uq_user_skills_tenant_owner_template_key",
        table_name="user_skills",
    )
    op.drop_column("user_skills", "template_content_sha256")
    op.drop_column("user_skills", "template_skill_key")
    op.drop_column("user_skills", "template_id")

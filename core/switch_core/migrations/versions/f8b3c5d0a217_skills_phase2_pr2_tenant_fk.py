"""Scope user_skills.saved_by_agent_id FK to tenant and index it.

Replaces the single-column FK added in e7a2b4c9f106 with a composite
(tenant_id, saved_by_agent_id) -> agents(tenant_id, id) ON DELETE SET NULL
constraint and adds an index on saved_by_agent_id for agent-delete scans.
"""

from alembic import op

revision = "f8b3c5d0a217"
down_revision = "e7a2b4c9f106"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.execute(
        "ALTER TABLE user_skills "
        "DROP CONSTRAINT IF EXISTS user_skills_saved_by_agent_id_fkey"
    )
    op.create_foreign_key(
        "fk_user_skills_saved_by_agent",
        "user_skills",
        "agents",
        ["tenant_id", "saved_by_agent_id"],
        ["tenant_id", "id"],
        ondelete="SET NULL (saved_by_agent_id)",
    )
    op.create_index(
        "ix_user_skills_saved_by_agent_id",
        "user_skills",
        ["saved_by_agent_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_user_skills_saved_by_agent_id", table_name="user_skills")
    op.drop_constraint(
        "fk_user_skills_saved_by_agent", "user_skills", type_="foreignkey"
    )
    op.create_foreign_key(
        "user_skills_saved_by_agent_id_fkey",
        "user_skills",
        "agents",
        ["saved_by_agent_id"],
        ["id"],
        ondelete="SET NULL",
    )

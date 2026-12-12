"""Add nullable `saved_by_agent_id` column on `user_skills`.

Marked `expand_only`: adds a nullable FK column referencing `agents.id` with
`ON DELETE SET NULL` so older pods continue to insert and update rows safely.
"""

import sqlalchemy as sa
from alembic import op

revision = "d1e5f2a8b309"
down_revision = "c8d4e1f9a207"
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


def downgrade() -> None:
    op.drop_column("user_skills", "saved_by_agent_id")

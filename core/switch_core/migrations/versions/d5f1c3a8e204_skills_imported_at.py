"""Add expand-only `user_skills.imported_at` timestamp column.

Marked `expand_only`: adds a single nullable timestamp column to `user_skills`
so imported skills record their real import date rather than reusing `updated_at`.
"""

import sqlalchemy as sa
from alembic import op

revision = "d5f1c3a8e204"
down_revision = "c2e4a8b1d903"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "user_skills",
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("user_skills", "imported_at")

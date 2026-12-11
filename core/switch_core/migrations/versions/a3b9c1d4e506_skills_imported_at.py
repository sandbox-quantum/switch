"""Add nullable `imported_at` timestamp column on `user_skills`.

Marked `expand_only`: adds a nullable column so older pods continue to insert
rows safely.
"""

import sqlalchemy as sa
from alembic import op

revision = "a3b9c1d4e506"
down_revision = "e7f4a2c91b03"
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

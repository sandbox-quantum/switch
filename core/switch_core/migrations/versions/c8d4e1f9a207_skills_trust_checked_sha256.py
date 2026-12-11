"""Add nullable `trust_checked_sha256` column on `user_skills`.

Marked `expand_only`: adds a nullable column so older pods continue to insert
and update rows safely. Newer pods only display `trust_status` / `trust_note`
when `trust_checked_sha256` matches the skill's current content hash.
"""

import sqlalchemy as sa
from alembic import op

revision = "c8d4e1f9a207"
down_revision = "a3b9c1d4e506"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "user_skills",
        sa.Column("trust_checked_sha256", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("user_skills", "trust_checked_sha256")

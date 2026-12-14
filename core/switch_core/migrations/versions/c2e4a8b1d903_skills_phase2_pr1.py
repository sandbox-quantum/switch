"""Add expand-only Skills phase 2 PR 1 provenance columns on `user_skills`.

Marked `expand_only`: adds nullable `source_url`, `source_kind`, and
`imported_content_sha256` columns to `user_skills` so older pods continue to
serve and can roll back cleanly.
"""

import sqlalchemy as sa
from alembic import op

revision = "c2e4a8b1d903"
down_revision = "b61ac7cab64b"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column("user_skills", sa.Column("source_url", sa.Text(), nullable=True))
    op.add_column("user_skills", sa.Column("source_kind", sa.Text(), nullable=True))
    op.add_column(
        "user_skills",
        sa.Column("imported_content_sha256", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("user_skills", "imported_content_sha256")
    op.drop_column("user_skills", "source_kind")
    op.drop_column("user_skills", "source_url")

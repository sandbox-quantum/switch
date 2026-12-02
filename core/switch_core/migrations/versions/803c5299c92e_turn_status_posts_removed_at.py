"""turn status posts: when the status was taken down

A nullable `removed_at` on `turn_status_posts`, set once a bridge has taken a
turn's status message down because the turn ended well, on a platform that
marks the asking message with how it ended instead of keeping the status as a
record (Discord). A row with it set is never drawn into again. Existing rows
start with it null, which is what they are: still shown.

Revision ID: 803c5299c92e
Revises: a6d3f1c8e925
Create Date: 2026-12-01 12:46:39.254653

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "803c5299c92e"
down_revision: str | None = "a6d3f1c8e925"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# A nullable column an older release never reads: it can go on serving.
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "turn_status_posts",
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("turn_status_posts", "removed_at")

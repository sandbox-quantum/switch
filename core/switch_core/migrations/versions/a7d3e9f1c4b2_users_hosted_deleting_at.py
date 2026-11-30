"""users.hosted_deleting_at: an account whose machines are being torn down

Set when an account's deletion, or a test-account reset, begins tearing
down its cloud machines, and cleared when a reset that keeps the login
finishes (a deletion removes the row). While set, no claim makes or revives
a machine for the account, so a sign-in during the wait can't bring back a
box whose disk is being removed.

Expand only: a nullable column, which an older release never reads.

Revision ID: a7d3e9f1c4b2
Revises: e4b9d1c7a2f5
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7d3e9f1c4b2"
down_revision: str | Sequence[str] | None = "e4b9d1c7a2f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("hosted_deleting_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "hosted_deleting_at")

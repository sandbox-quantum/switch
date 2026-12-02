"""room schedule skipped runs

Revision ID: a6f3c2d91e07
Revises: a6d3f1c8e925
Create Date: 2026-11-30 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a6f3c2d91e07"
down_revision: str | None = "a6d3f1c8e925"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "room_schedules",
        sa.Column("last_skipped_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "room_schedules", sa.Column("last_skip_reason", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("room_schedules", "last_skip_reason")
    op.drop_column("room_schedules", "last_skipped_at")

"""cloud machines wake held at: a wake held until a critical update moves the box

A nullable `wake_held_at` column on `cloud_machines`: when Core held a wake of
an asleep box behind on a critical box image update, so the operator moves it
first and it never starts on the old image. Core wakes it once it runs the
new image, or after `CRITICAL_WAKE_HOLD` anyway, with an alert. `woken_old_at` records that last case, so the update sweep
doesn't put the box straight back to sleep before its reply can start.

Expand only: a release from before this revision never reads the column.

Revision ID: fd59538d63a9
Revises: 8d3f6b2a1c57
Create Date: 2026-12-16 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "fd59538d63a9"
down_revision: str | Sequence[str] | None = "8d3f6b2a1c57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "cloud_machines",
        sa.Column("wake_held_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "cloud_machines",
        sa.Column("woken_old_at", sa.DateTime(timezone=True), nullable=True),
    )
    # The few boxes with a held wake, read every sweep and health question.
    op.create_index(
        "ix_cloud_machines_wake_held_at",
        "cloud_machines",
        ["wake_held_at"],
        postgresql_where=sa.text("wake_held_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_cloud_machines_wake_held_at", table_name="cloud_machines")
    op.drop_column("cloud_machines", "woken_old_at")
    op.drop_column("cloud_machines", "wake_held_at")

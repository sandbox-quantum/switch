"""cloud machines box rollback: stuck boxes moved back, and no-room retries

Nullable columns on `cloud_machines` for the box image rollout's automatic
rollback:

- `stuck_at`: when the box operator said this box is stuck on its update's
  target (it never came ready there). Its wakes are held, as for a critical
  move, until the operator moves it back.
- `rolled_back_at`, `rolled_back_target`: when the operator moved it back,
  and from which target (its short digest), so a box held back on a critical
  update stays listed until it runs that target or a newer one.
- `rollback_failed_at`: the box was moved back and didn't come ready on its old
  image either; listed in its target's alert until it comes ready.
- `no_room_retries`, `no_room_retry_at`: Core's own retries of a start the
  cluster had no room for, with their back-off.

Expand only: a release from before this revision never reads the columns.

Revision ID: 3b7e1c9a5d24
Revises: fd59538d63a9
Create Date: 2026-12-20 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3b7e1c9a5d24"
down_revision: str | Sequence[str] | None = "fd59538d63a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    for name in (
        "stuck_at",
        "rolled_back_at",
        "rollback_failed_at",
        "no_room_retry_at",
    ):
        op.add_column(
            "cloud_machines", sa.Column(name, sa.DateTime(timezone=True), nullable=True)
        )
    op.add_column(
        "cloud_machines", sa.Column("rolled_back_target", sa.Text(), nullable=True)
    )
    op.add_column(
        "cloud_machines", sa.Column("no_room_retries", sa.Integer(), nullable=True)
    )
    # The few boxes stuck, rolled back or waiting for room, read every sweep.
    for name in ("stuck_at", "rolled_back_at", "no_room_retry_at"):
        op.create_index(
            f"ix_cloud_machines_{name}",
            "cloud_machines",
            [name],
            postgresql_where=sa.text(f"{name} IS NOT NULL"),
        )


def downgrade() -> None:
    for name in ("stuck_at", "rolled_back_at", "no_room_retry_at"):
        op.drop_index(f"ix_cloud_machines_{name}", table_name="cloud_machines")
    for name in (
        "no_room_retries",
        "rolled_back_target",
        "no_room_retry_at",
        "rollback_failed_at",
        "rolled_back_at",
        "stuck_at",
    ):
        op.drop_column("cloud_machines", name)

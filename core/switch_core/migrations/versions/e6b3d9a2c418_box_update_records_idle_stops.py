"""Box image updates: a box stopped while quiet, woken on the new image

A box behind the target image is now put to sleep at its first quiet spell,
with no owner notice, and woken again once it runs the new image. Its row in
`box_update_records` then has no `notified_at` or `stop_at`, so both become
nullable, and `woken_at` records the wake so it happens once per stop.
`hosted_operator_reports.rollout_target_since` keeps when the operator first
reported its target, which an update's deadline counts from.

Expand only: an older release reads a row with no `notified_at` as an owner
not yet told, whose notice insert then finds the row and sends nothing, and
it never reads the new columns.

Revision ID: e6b3d9a2c418
Revises: b4e8c2d7f915
Create Date: 2026-12-08 11:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e6b3d9a2c418"
down_revision: str | Sequence[str] | None = "b4e8c2d7f915"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.alter_column("box_update_records", "notified_at", nullable=True)
    op.alter_column("box_update_records", "stop_at", nullable=True)
    op.add_column(
        "box_update_records",
        sa.Column("woken_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "hosted_operator_reports",
        sa.Column("rollout_target_since", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("hosted_operator_reports", "rollout_target_since")
    op.drop_column("box_update_records", "woken_at")
    op.execute(
        "DELETE FROM box_update_records WHERE notified_at IS NULL OR stop_at IS NULL"
    )
    op.alter_column("box_update_records", "stop_at", nullable=False)
    op.alter_column("box_update_records", "notified_at", nullable=False)

"""box_update_records: what Core did about a box's pending image update

One row per box and target image: the update's severity, when the owner was
told (a critical update), when the box is to be stopped and when it was. The
first insert for a box and image wins, so the owner is told once however
many Core processes run the sweep. Global, as `cloud_machines` is, and gone
with its machine.

Expand only: a new table, which an older release never reads.

Revision ID: c3e8a1f5d2b7
Revises: 5f2c8e1a9d47
Create Date: 2026-12-01 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3e8a1f5d2b7"
down_revision: str | Sequence[str] | None = "5f2c8e1a9d47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.create_table(
        "box_update_records",
        sa.Column(
            "machine_id",
            sa.Text(),
            sa.ForeignKey("cloud_machines.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("image", sa.Text(), primary_key=True),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("stop_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "severity IN ('critical', 'high', 'medium', 'low')",
            name="ck_box_update_record_severity",
        ),
    )


def downgrade() -> None:
    op.drop_table("box_update_records")

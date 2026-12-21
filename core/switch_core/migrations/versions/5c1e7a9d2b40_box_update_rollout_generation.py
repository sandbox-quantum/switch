"""box update rollout generation: a hold and resume starts every box's clock again

`hosted_operator_reports.rollout_generation` and `rollout_generation_image`:
the box operator's count of holds and resumes for its target (by short
digest), as it reports it with its health question. `box_update_records.
generation`: the generation a box's turn (`movable_at`) and notice belong to.
After a resume, a turn or notice from an earlier generation counts for
nothing, so each box is told again and gets its full notice before any stop,
whether or not Core saw the hold. `box_update_records.emailed_at`: when the
owner was emailed about this box's update, so they're emailed at most once
per box and image, as before, however often its notice time is set again.

Expand only: a release from before this revision never reads the columns.

Revision ID: 5c1e7a9d2b40
Revises: 100f586ab197
Create Date: 2026-12-16 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5c1e7a9d2b40"
down_revision: str | Sequence[str] | None = "100f586ab197"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "hosted_operator_reports",
        sa.Column("rollout_generation", sa.Integer(), nullable=True),
    )
    op.add_column(
        "hosted_operator_reports",
        sa.Column("rollout_generation_image", sa.Text(), nullable=True),
    )
    op.add_column(
        "box_update_records", sa.Column("generation", sa.Integer(), nullable=True)
    )
    op.add_column(
        "box_update_records",
        sa.Column("emailed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("box_update_records", "emailed_at")
    op.drop_column("box_update_records", "generation")
    op.drop_column("hosted_operator_reports", "rollout_generation_image")
    op.drop_column("hosted_operator_reports", "rollout_generation")

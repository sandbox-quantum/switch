"""box update records movable at: when a box's turn came for its update

A nullable `movable_at` column on `box_update_records`: when Core first saw
the box awake, behind its target, and named by the operator as one it would
move now. A `low` or `high` update's deadline for the box counts from then,
or from the update's publication if later (`visibility.box_updates`), so a
canary gate that held for a while doesn't put every awake box past its
deadline at once.

Expand only: a release from before this revision never reads the column.

Revision ID: 100f586ab197
Revises: 0aeb97186e99
Create Date: 2026-12-15 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "100f586ab197"
down_revision: str | Sequence[str] | None = "0aeb97186e99"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "box_update_records",
        sa.Column("movable_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("box_update_records", "movable_at")

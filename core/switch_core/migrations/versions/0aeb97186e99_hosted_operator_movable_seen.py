"""hosted operator movable seen: when the operator last named its movable boxes

A nullable `rollout_movable_seen_at` column on `hosted_operator_reports`: when
the box operator's report last carried the boxes its image update would move
now. Core holds every update stop while an operator that has named them
before goes quiet, or reports without them (`visibility.box_updates`), rather
than stopping every box behind.

Expand only: a release from before this revision never reads the column.

Revision ID: 0aeb97186e99
Revises: b7c3e9d14a62
Create Date: 2026-12-15 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0aeb97186e99"
down_revision: str | Sequence[str] | None = "b7c3e9d14a62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "hosted_operator_reports"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column("rollout_movable_seen_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column(TABLE, "rollout_movable_seen_at")

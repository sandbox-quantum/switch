"""hosted operator rollout: the box operator's image update summary

A nullable `rollout` column on `hosted_operator_reports`, from the operator's
report with each claim: the stage its image update is at, the boxes it has
moved per stage, what is holding it up, and the target's short digest. Core
reports it as the `switch.hosted.rollout_*` gauges. Null from an operator
that doesn't send it.

Expand only: a release from before this revision never reads the column.

Revision ID: e7a2c9f4b816
Revises: d4f8b2a6c913
Create Date: 2026-12-03 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e7a2c9f4b816"
down_revision: str | None = "d4f8b2a6c913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "hosted_operator_reports"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("rollout", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column(TABLE, "rollout")

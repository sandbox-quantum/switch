"""hosted self-check reports: the box cluster's latest self-check

The box cluster's hourly self-check posts its results to Core
(`/gateway/hosted-selfcheck/report`, on its own bearer), and the cluster
dashboard shows the latest. One row (`id = "cluster"`), replaced by each
report: fixed check names, states and short reasons of fixed words, never a
name, host or person.

Expand only: a release from before this revision never reads the table.

Revision ID: e7c2a9f4b1d6
Revises: f6a1b4c7d508
Create Date: 2026-12-22 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e7c2a9f4b1d6"
down_revision: str | None = "f6a1b4c7d508"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "hosted_selfcheck_reports"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("ran_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("results", postgresql.JSONB(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table(TABLE)

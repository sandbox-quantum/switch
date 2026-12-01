"""cloud machines: claimed_at

`cloud_machines.claimed_at` is when the owner last claimed the machine, new or
brought back (unretained or revived). A box with no managed agents yet,
claimed less than `HOSTED_ONBOARDING_GRACE_HOURS` ago, is onboarding: the
hosted sweep never retains or removes it, and an idle one sleeps instead.
Existing rows start null: no grace, so every box already running keeps
today's rules until its next claim.

Expand only: a release from before this revision never reads or writes the
column.

Revision ID: c7e1a4b9d2f3
Revises: b7e4a2c9d1f3
Create Date: 2026-11-30 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e1a4b9d2f3"
down_revision: str | None = "b7e4a2c9d1f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "cloud_machines",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("cloud_machines", "claimed_at")

"""organization_trial_lifecycle: track unpaid trial expiry, warning, and 30-day purge

Adds nullable trial lifecycle columns (`trial_ends_at`, `trial_converted_at`,
`trial_warning_sent_at`, `trial_purge_scheduled_at`) to `organizations` so
unpaid trial organizations are warned with an export offer and purged within
30 days of trial end.

Expand only: nullable columns ignored by older releases.

Revision ID: e5f9a0b3d406
Revises: d4e8f9a2c305
Create Date: 2026-12-10 10:45:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f9a0b3d406"
down_revision: str | None = "d4e8f9a2c305"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("trial_ends_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "organizations",
        sa.Column("trial_converted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "organizations",
        sa.Column("trial_warning_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "organizations",
        sa.Column(
            "trial_purge_scheduled_at", sa.DateTime(timezone=True), nullable=True
        ),
    )


def downgrade() -> None:
    op.drop_column("organizations", "trial_purge_scheduled_at")
    op.drop_column("organizations", "trial_warning_sent_at")
    op.drop_column("organizations", "trial_converted_at")
    op.drop_column("organizations", "trial_ends_at")

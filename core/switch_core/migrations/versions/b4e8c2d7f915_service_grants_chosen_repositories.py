"""service_grants: what the owner chose, apart from where it is placed

A grant's `resources` say what a token reaches now: for GitHub, one
installation of the App in use and the repositories it reaches there.
`chosen_resources` keep what the owner chose, with why each one that isn't
reached is not, so a grant survives the workspace changing GitHub Apps and
moves back when it can. `reach_checked_at` is when that was last checked
with GitHub.

Expand only: one column defaulting to an empty object and one nullable. A
release from before this revision writes neither, and the next check fills
them from `resources`.

Revision ID: b4e8c2d7f915
Revises: a7d3e91c4b62
Create Date: 2026-12-08 08:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "b4e8c2d7f915"
down_revision: str | Sequence[str] | None = "a7d3e91c4b62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "service_grants",
        sa.Column(
            "chosen_resources",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "service_grants",
        sa.Column("reach_checked_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("service_grants", "reach_checked_at")
    op.drop_column("service_grants", "chosen_resources")

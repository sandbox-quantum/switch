"""box update targets: the box image updates Core has seen, in order

`box_update_targets`: each box image update target Core has seen (from
`HOSTED_BOX_UPDATE` or the operator's reported target), by its short digest,
with its urgency, when it was published, when Core first saw it, and who
named the urgency (`config`, `operator`, or `seen` for low by default). A box
behind on several updates is handled with the highest urgency among those it
hasn't received yet (`visibility.box_updates`). Only the latest 20 are kept.

Expand only: a release from before this revision never reads the table.

Revision ID: 8d3f6b2a1c57
Revises: 5c1e7a9d2b40
Create Date: 2026-12-16 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8d3f6b2a1c57"
down_revision: str | Sequence[str] | None = "5c1e7a9d2b40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.create_table(
        "box_update_targets",
        sa.Column("digest", sa.Text(), primary_key=True),
        sa.Column("image", sa.Text(), nullable=False),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("named_by", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "severity IN ('critical', 'high', 'low')",
            name="ck_box_update_target_severity",
        ),
    )


def downgrade() -> None:
    op.drop_table("box_update_targets")

"""room schedules: quiet ones stay in Switch

A quiet schedule's post reaches the agents it names but is not sent to the
room's messaging app, so a sweep every few minutes does not fill the channel
people read. Existing schedules stay `false` and keep posting where they did.

Marked `expand_only`: a column with a default only adds to the schema, and a
release that does not know it never reads or writes it.

Revision ID: e4a7c1f9b2d6
Revises: bd4f29bd588b
Create Date: 2026-12-11 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4a7c1f9b2d6"
down_revision: str | None = "bd4f29bd588b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "room_schedules",
        sa.Column(
            "quiet",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("room_schedules", "quiet")

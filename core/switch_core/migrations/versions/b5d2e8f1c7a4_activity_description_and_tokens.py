"""session activity: a tool call's description and tool, a turn's tokens and background work

`session_activity_items.description` holds what a tool call is for, in the
agent's own words, where the agent said, and `tool` the name of the tool it
called, where its host said. `session_activity_items.output_tokens`
holds, on a turn's own row, the tokens the agent has written so far, where its
host counts them as they stream. `background` holds, on a turn's own row, the
work the agent has left running in the background, as it stands now. They are
what a platform's status shows while a turn runs.

Expand only: a release from before this revision never reads the columns.

Revision ID: b5d2e8f1c7a4
Revises: 8c41e7a2d5f3
Create Date: 2026-12-16 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "b5d2e8f1c7a4"
down_revision: str | None = "8c41e7a2d5f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "session_activity_items",
        sa.Column("description", sa.Text(), nullable=True),
    )
    op.add_column(
        "session_activity_items",
        sa.Column("tool", sa.Text(), nullable=True),
    )
    op.add_column(
        "session_activity_items",
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "session_activity_items",
        sa.Column("background", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("session_activity_items", "background")
    op.drop_column("session_activity_items", "output_tokens")
    op.drop_column("session_activity_items", "tool")
    op.drop_column("session_activity_items", "description")

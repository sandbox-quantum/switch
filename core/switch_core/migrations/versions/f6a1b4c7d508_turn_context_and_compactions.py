"""turn_context_and_compactions: keep how full a turn left the context

Adds nullable `context_used_tokens`, `context_window_tokens` and
`compactions` to `session_activity_items`, set on an ended turn's own row:
how full the provider's context was as the turn ended, and the compactions
it made during the turn. They go with the row, under its retention.

Expand only: nullable columns ignored by older releases.

Revision ID: f6a1b4c7d508
Revises: b3d6f1a8c420
Create Date: 2026-12-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "f6a1b4c7d508"
down_revision: str | None = "b3d6f1a8c420"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "session_activity_items",
        sa.Column("context_used_tokens", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "session_activity_items",
        sa.Column("context_window_tokens", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "session_activity_items",
        sa.Column("compactions", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("session_activity_items", "compactions")
    op.drop_column("session_activity_items", "context_window_tokens")
    op.drop_column("session_activity_items", "context_used_tokens")

"""collaboration_bridges.adapter_state: what an adapter keeps between runs

A nullable JSONB column on `collaboration_bridges` for state an adapter keeps
of its own between runs (an event queue and its position, say), apart from
the connection config an admin edits. It is written only while the process
that writes it holds the bridge, and never by an edit, so it is not part of
`connection_config`.

Expand only: a release from before this revision never reads the column.

Revision ID: 44f12dc6c6a7
Revises: 3b7e1c9a5d24
Create Date: 2026-12-14 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "44f12dc6c6a7"
down_revision: str | None = "3b7e1c9a5d24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "collaboration_bridges",
        sa.Column("adapter_state", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("collaboration_bridges", "adapter_state")

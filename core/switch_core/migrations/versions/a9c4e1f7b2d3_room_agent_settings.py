"""room agent settings: an agent's own settings in one room

`room_agents.settings` holds what a managed agent runs with in that room in
place of its definition's: a model, advanced configuration merged over the
definition's, and instructions added to the definition's. Null where the
agent runs in the room as defined.

Expand only: a release from before this revision never reads the column.

Revision ID: a9c4e1f7b2d3
Revises: c7d2e9a4f816
Create Date: 2026-12-11 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a9c4e1f7b2d3"
down_revision: str | None = "c7d2e9a4f816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "room_agents",
        sa.Column("settings", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("room_agents", "settings")

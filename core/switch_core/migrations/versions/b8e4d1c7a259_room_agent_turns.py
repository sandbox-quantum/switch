"""room agent turns

Revision ID: b8e4d1c7a259
Revises: a6f3c2d91e07
Create Date: 2026-11-30 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8e4d1c7a259"
down_revision: str | None = "a6f3c2d91e07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "rooms",
        sa.Column("agent_turns", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("rooms", "agent_turns")

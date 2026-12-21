"""session activity: a tool call's target room id for cross-room posts

`session_activity_items.target_room_id` records the room a Switch posting tool
(`post_message`, `send_targeted_message`, `send_attachment`) targeted when the
agent passed `room_id`. Console and web clients read it directly from the
activity feed to show a cross-room post row without depending on local tool
details.

Expand only: a release from before this revision never reads the column.

Revision ID: c8f1a2b4d903
Revises: 52f9cd717c8f
Create Date: 2026-12-21 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8f1a2b4d903"
down_revision: str | None = "52f9cd717c8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "session_activity_items",
        sa.Column("target_room_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("session_activity_items", "target_room_id")

"""merge the room_user_skills merges with main's session-activity context head

Main's `f6a1b4c7d508` (session_activity_items context and compactions)
follows `b3d6f1a8c420`; ours, `abad68c23610`, joins that same revision with
the room_user_skills merge. Neither touches the other's tables, so this only
joins the two heads. As the earlier merges do, it joins them rather than
re-parenting either.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: 923ef0b01066
Revises: f6a1b4c7d508, abad68c23610
Create Date: 2026-12-22

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "923ef0b01066"
down_revision: str | Sequence[str] | None = ("f6a1b4c7d508", "abad68c23610")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

"""merge the room_user_skills merges with main's plug-in looks head

Main's `d7a4c1e86b52` (how an app is shown) and `e1b5d2f97a63` (an app's
look kept by the workspace) follow `f6a1b4c7d508`; ours, `923ef0b01066`,
joins that same revision with the room_user_skills merges. Neither touches
the other's tables, so this only joins the two heads. As the earlier merges
do, it joins them rather than re-parenting either.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: be7ac84f0b14
Revises: e1b5d2f97a63, 923ef0b01066
Create Date: 2026-12-22

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "be7ac84f0b14"
down_revision: str | Sequence[str] | None = ("e1b5d2f97a63", "923ef0b01066")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

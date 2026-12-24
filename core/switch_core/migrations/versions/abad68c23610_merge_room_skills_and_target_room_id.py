"""merge the room_user_skills merge with main's target_room_id merge

Main's `b3d6f1a8c420` joins its hosted plug-ins revision with the
target_room_id merge; ours, `cf05faad0ccd`, joins room_user_skills with the
same hosted plug-ins revision. Neither touches the other's tables, so this
only joins the two heads. As the earlier merges do, it joins them rather than
re-parenting either.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: abad68c23610
Revises: b3d6f1a8c420, cf05faad0ccd
Create Date: 2026-12-22

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "abad68c23610"
down_revision: str | Sequence[str] | None = ("b3d6f1a8c420", "cf05faad0ccd")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

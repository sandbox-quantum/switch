"""merge the room_user_skills merges with main's withheld-permissions head

Main's `6c2a9e4f1b37` (service_grants.withheld_permissions) follows
`e1b5d2f97a63`; ours, `be7ac84f0b14`, joins that same revision with the
room_user_skills merges. Neither touches the other's tables, so this only
joins the two heads. As the earlier merges do, it joins them rather than
re-parenting either.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: 2ad7638fad12
Revises: 6c2a9e4f1b37, be7ac84f0b14
Create Date: 2026-12-22

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "2ad7638fad12"
down_revision: str | Sequence[str] | None = ("6c2a9e4f1b37", "be7ac84f0b14")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

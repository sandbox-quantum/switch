"""merge room_user_skills with main's hosted plug-ins head

Both `c4a7e2d9b815` (room_user_skills) and main's `c9e2f5a7d314` (plug-ins
hosted by Switch) follow `52f9cd717c8f`. Neither touches the other's tables,
so this only joins the two heads. As the earlier merges do, it joins them
rather than re-parenting either: a database that already ran one runs the
other next, then this.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: cf05faad0ccd
Revises: c4a7e2d9b815, c9e2f5a7d314
Create Date: 2026-12-22

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "cf05faad0ccd"
down_revision: str | Sequence[str] | None = ("c4a7e2d9b815", "c9e2f5a7d314")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

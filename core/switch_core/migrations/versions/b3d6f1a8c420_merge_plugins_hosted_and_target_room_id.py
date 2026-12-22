"""merge hosted plug-ins head with target_room_id merge head

`main` added `c9e2f5a7d314` (plug-ins hosted by Switch) on top of
`52f9cd717c8f`, while this branch already had merge `9a4e7c2f1b86` joining
`52f9cd717c8f` and `c8f1a2b4d903` (`session_activity_items.target_room_id`).
Neither touches the other's tables or columns, so this merge joins both heads
without re-parenting any published revision.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: b3d6f1a8c420
Revises: c9e2f5a7d314, 9a4e7c2f1b86
Create Date: 2026-12-22

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "b3d6f1a8c420"
down_revision: str | Sequence[str] | None = ("c9e2f5a7d314", "9a4e7c2f1b86")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

"""merge session_activity target_room_id head with main head

`c8f1a2b4d903` (nullable `session_activity_items.target_room_id`) branched off
`3b7e1c9a5d24`, while `main` added `44f12dc6c6a7`
(`collaboration_bridges.adapter_state`) and `52f9cd717c8f`
(`ix_session_activity_items_running_turns`). Neither touches the other's
column or index, so this merge joins the two heads without re-parenting
`c8f1a2b4d903` (preserving upgrades for databases already at `c8f1a2b4d903`).

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: 9a4e7c2f1b86
Revises: 52f9cd717c8f, c8f1a2b4d903
Create Date: 2026-12-21

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "9a4e7c2f1b86"
down_revision: str | Sequence[str] | None = ("52f9cd717c8f", "c8f1a2b4d903")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

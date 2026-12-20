"""merge main's head and the hosted-agents v2 head a sixteenth time

`main` added one revision after the fifteenth merge: `8e3f1a6c2d94`, a
`users.organizations_created` count for the one-organization rule. Nothing in
the hosted-agents v2 chain after that merge (`b7e4a2c9d1f3`, a migration
retry's attempt and box generation; `c7e1a4b9d2f3`, a box's `claimed_at`)
reads or writes that column, and main's revision touches none of theirs. So
this merge only joins the two heads. As the earlier merges did, it joins them
rather than re-parenting either.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: e4b9d1c7a2f5
Revises: c7e1a4b9d2f3, 8e3f1a6c2d94
Create Date: 2026-11-30

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "e4b9d1c7a2f5"
down_revision: str | Sequence[str] | None = ("c7e1a4b9d2f3", "8e3f1a6c2d94")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

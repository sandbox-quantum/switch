"""merge the support requests head and main's telemetry pseudonym key head

Both branched from `c8d9e0f1a2b3`: `f3a8c1d5e7b9` adds `support_requests`,
and main's `b6d2e9f4a1c7` adds `deployment_identity.pseudonym_key`. Neither
touches the other's table, so this merge only joins the two heads rather than
re-parenting either.

It is not marked `expand_only`: `record_expand_only` records a revision with
its one parent, and a merge has two.

Revision ID: a9c4e2f7b1d3
Revises: f3a8c1d5e7b9, b6d2e9f4a1c7
Create Date: 2026-12-02

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "a9c4e2f7b1d3"
down_revision: str | Sequence[str] | None = ("f3a8c1d5e7b9", "b6d2e9f4a1c7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

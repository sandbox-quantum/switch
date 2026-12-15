"""users: when the Free Beta dialog was first shown

The dashboard and Switch Console each show a "Free Beta for Switch Cloud"
dialog once. Keeping when the person was first shown it on the person lets
whichever shows it second leave it out. Every existing row starts with none.

Expand only: a nullable column, which a release from before this revision
neither reads nor writes.

Revision ID: 182e110d454d
Revises: c35549201790
Create Date: 2026-12-05 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "182e110d454d"
down_revision: str | Sequence[str] | None = "c35549201790"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("free_beta_seen_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "free_beta_seen_at")

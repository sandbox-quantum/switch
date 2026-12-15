"""users.created_directory_organization_id: the directory organization a person created

Where organizations are created in the account every Switch product shares,
the members service answers the person creating one with the organization
they created, the same one however often they ask. Kept on their `users` row
as soon as it answers, so that creating it again after a failure part-way
(the organization made there but not yet linked here) is not refused for
the membership that organization now gives them
(`gateway/workspace_creation.py`).

Expand only: a release from before this revision neither reads nor writes
the column.

Revision ID: a1d7c3e9f402
Revises: c4e1a7d93b52
Create Date: 2026-12-01 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1d7c3e9f402"
down_revision: str | None = "c4e1a7d93b52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("created_directory_organization_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "created_directory_organization_id")

"""agent management: what a controller says it can do

Every controller reports the same version, so Core cannot tell from it which
operations one accepts: an older one refuses a browser sign-in
(`provider.login` with `method: "browser"`). A controller now lists what it
can do in its status (`controller.features`), and `features` keeps the list
from its last stored status. Null for a controller older than that field.

Expand only: a release from before this revision never reads the column.

Revision ID: d4f8b2a6c913
Revises: b8e4d1c7a259
Create Date: 2026-12-03 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4f8b2a6c913"
down_revision: str | None = "b8e4d1c7a259"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "agent_controllers"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("features", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column(TABLE, "features")

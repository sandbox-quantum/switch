"""plug-ins: how each is shown where apps are listed

`plugins` gains `about`: the steps of how the plug-in works, the colour of
its tile and the path of its cover image, each optional.

Expand only: a release from before this revision never reads the column,
which has a default.

Revision ID: d7a4c1e86b52
Revises: f6a1b4c7d508
Create Date: 2026-12-22 14:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d7a4c1e86b52"
down_revision: str | None = "f6a1b4c7d508"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "plugins",
        sa.Column(
            "about",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("plugins", "about")

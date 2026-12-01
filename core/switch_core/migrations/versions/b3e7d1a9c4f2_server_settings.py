"""server_settings: what the operator turns on or off for the whole server

Revision ID: b3e7d1a9c4f2
Revises: 3f7ef60b3c12

One global table, carrying no tenant and no policy (`db/rls_ddl.py`,
GLOBAL_TABLES): a row per setting, `value` in the shape its key's owner reads.
The first key is `auto_route_disabled`, written by `switch-auto-route` and read
by every replica (`decision/gate.py`). No row means the setting's default, so
there is no data step.

Expand only: a new table, which an older release never reads.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b3e7d1a9c4f2"
down_revision: str | Sequence[str] | None = "3f7ef60b3c12"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.create_table(
        "server_settings",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("key"),
    )


def downgrade() -> None:
    op.drop_table("server_settings")

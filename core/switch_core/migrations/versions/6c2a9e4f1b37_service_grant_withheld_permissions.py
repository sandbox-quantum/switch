"""service grant withheld permissions: what a grant's last token was made without

`service_grants.withheld_permissions` (JSONB, default `[]`): the level's
optional permissions the grant's last token was made with less of, each
{permission, level, given, missing_from, account, url}. For GitHub these
are the permissions the App does not ask for ("app") or its installation
has not accepted yet ("installation"), such as Issues on an App or
installation from before it asked for it. `get_my_context` reads it so an
agent can say why it cannot reach them and who fixes it.

Expand only: a release from before this revision never reads the column.

Revision ID: 6c2a9e4f1b37
Revises: 52f9cd717c8f
Create Date: 2026-12-21 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "6c2a9e4f1b37"
down_revision: str | Sequence[str] | None = "52f9cd717c8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "service_grants",
        sa.Column(
            "withheld_permissions",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("service_grants", "withheld_permissions")

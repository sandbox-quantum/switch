"""plugins: what the relay needs to reach a plug-in's store

Agents reach a plug-in's store through Switch (`plugins/relay.py`), which
forwards what they send with a pass. `relay_url` is the address Switch itself
reaches the store at, when it is not the `base_url` browsers use (an address
inside the cluster); `open_paths`, the GET paths the store serves with no pass
(its publish script); `self_checked_paths`, the GET path prefixes the store
checks a token of its own on (its view pages).

Expand only: three columns with defaults, read by nothing that runs before.

Revision ID: e3b9d4a7c612
Revises: a8f3c6d1e2b7
Create Date: 2026-12-21 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e3b9d4a7c612"
down_revision: str | None = "a8f3c6d1e2b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column("plugins", sa.Column("relay_url", sa.Text(), nullable=True))
    for name in ("open_paths", "self_checked_paths"):
        op.add_column(
            "plugins",
            sa.Column(
                name,
                postgresql.JSONB(),
                nullable=False,
                server_default=sa.text("'[]'::jsonb"),
            ),
        )


def downgrade() -> None:
    for name in ("self_checked_paths", "open_paths", "relay_url"):
        op.drop_column("plugins", name)

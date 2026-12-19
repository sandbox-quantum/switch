"""secret requests: one per agent and name, whatever the room

An agent's request for a secret (`pending_agent_requests` of kind `secret`)
is kept per room, but there may be only one per agent and name, case aside,
across every room. A unique index over the kind's rows lets the request be
made with one `INSERT … ON CONFLICT`, so two asks at once cannot both make one.

Expand only: no release from before this revision writes a row of this kind.

Revision ID: f1c8a3d6b402
Revises: d4a7c2e9b815
Create Date: 2026-12-10 13:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f1c8a3d6b402"
down_revision: str | Sequence[str] | None = "d4a7c2e9b815"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.create_index(
        "uq_pending_agent_requests_secret",
        "pending_agent_requests",
        ["tenant_id", "kind", "target_key"],
        unique=True,
        postgresql_where=sa.text("kind = 'secret'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_pending_agent_requests_secret", table_name="pending_agent_requests"
    )

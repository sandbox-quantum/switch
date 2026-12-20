"""hosted migration retry: `attempt`, `rolled_back_from`, `box_generation`

A move rolled back past its flip names its box for removal, and that box's
namespace is never issued again. An operator's `retry` starts the move again
under a fresh name, at most twice:

- `attempt`: 0 for the first move, then 1 and 2 after each retry;
- `rolled_back_from`: the step a rollback undid, so a retry knows the box was
  made (past the flip) and is the one removed;
- `cloud_machines.box_generation`: which box of the machine is its current
  one, 0 until a retry. A box's keyed id, and so its namespace, comes from
  the machine id and its generation (`visibility/box_identity.py`).

Expand only: a process from before this revision never reads the columns,
and an insert that leaves them out stores 0 and NULLs, a first move.

Revision ID: b7e4a2c9d1f3
Revises: 5c50c7ae76dd
Create Date: 2026-11-28 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e4a2c9d1f3"
down_revision: str | None = "5c50c7ae76dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "cloud_machines",
        sa.Column("box_generation", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "hosted_migrations",
        sa.Column("attempt", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "hosted_migrations", sa.Column("rolled_back_from", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("hosted_migrations", "rolled_back_from")
    op.drop_column("hosted_migrations", "attempt")
    op.drop_column("cloud_machines", "box_generation")

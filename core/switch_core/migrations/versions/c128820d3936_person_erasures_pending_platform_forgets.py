"""person_erasures.pending_platform_forgets: platform forgets a resumed request redoes

An erasure deletes an identity's rows in one transaction and then has its
bridge forget them on the platform. A process that stopped between the two
left that forget undone, and nothing said so: the identity was gone, so a
resumed request found nothing to do. Each request now keeps what is still to
forget on a platform, written in the transaction that deletes the identity and
taken off once the bridge has forgotten them, so a resumed request redoes it.

Expand only: a release from before this revision never reads the column, and
its default is the empty list.

Revision ID: c128820d3936
Revises: 1eb3bbe76fe1
Create Date: 2026-12-17 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c128820d3936"
down_revision: str | None = "1eb3bbe76fe1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "person_erasures",
        sa.Column(
            "pending_platform_forgets",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("person_erasures", "pending_platform_forgets")

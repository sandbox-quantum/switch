"""channel connection notices: existing channels are not told

`d4a8f2c6e1b7` made each bridge tell, at its next start, every channel
already bound to a room that it is connected to Switch. Channels bound before
the notice existed are recorded here instead, with `predates_notice` set, so
only channels bound from now on are told.

Marked `expand_only`: a column with a default, which a process from before it
never reads, and rows a process from before it skips as told.

Revision ID: b1cd35fd8d20
Revises: f4b9c2e8a3d1
Create Date: 2026-12-04 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b1cd35fd8d20"
down_revision: str | Sequence[str] | None = "f4b9c2e8a3d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "channel_connection_notices"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column(
            "predates_notice",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.execute(
        f'INSERT INTO "{TABLE}" '
        "(tenant_id, bridge_id, external_channel_id, predates_notice) "
        "SELECT DISTINCT tenant_id, bridge_id, external_channel_id, true "
        "FROM rooms "
        "WHERE bridge_id IS NOT NULL AND external_channel_id IS NOT NULL "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    # The rows stay: without them, each bridge would tell those channels at
    # its next start.
    op.drop_column(TABLE, "predates_notice")

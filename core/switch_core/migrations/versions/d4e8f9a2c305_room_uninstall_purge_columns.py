"""room_uninstall_purge_columns: flag rooms when a messaging app is uninstalled

Adds `bridge_disconnected_at` and `messages_purge_after` to `rooms` so that
when a Slack, Teams, or Discord app is uninstalled or disconnected, its
rooms are flagged and their messages/artifacts are automatically purged after
the grace period (30 days).

Expand only: nullable columns ignored by older releases.

Revision ID: d4e8f9a2c305
Revises: c3f7e8a1b204
Create Date: 2026-12-10 10:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e8f9a2c305"
down_revision: str | None = "c3f7e8a1b204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "rooms",
        sa.Column(
            "bridge_disconnected_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "rooms",
        sa.Column(
            "messages_purge_after", sa.DateTime(timezone=True), nullable=True
        ),
    )


def downgrade() -> None:
    op.drop_column("rooms", "messages_purge_after")
    op.drop_column("rooms", "bridge_disconnected_at")

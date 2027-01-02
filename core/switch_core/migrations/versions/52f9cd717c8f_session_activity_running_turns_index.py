"""an index for the turns running in a room

The router asks, for each message written in a room whose people read its
threads as one conversation (Zulip), which agents have a turn running there,
so it can pass the message to them as context. `session_activity_items`
holds every step of every turn reported, and no index led on the room.

Partial: only a turn's own row, while it runs, is looked for this way, so the
index stays as small as the number of turns running. Built with
`create_index_concurrently`: the table takes a write for every step a
session reports.

Expand only: a process from before this revision does not need it.

Revision ID: 52f9cd717c8f
Revises: 44f12dc6c6a7
Create Date: 2026-12-18 00:00:00.000000

"""

from collections.abc import Sequence

from switch_core.db.concurrent_index import (
    create_index_concurrently,
    drop_index_concurrently,
)

revision: str = "52f9cd717c8f"
down_revision: str | Sequence[str] | None = "44f12dc6c6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    create_index_concurrently(
        "ix_session_activity_items_running_turns",
        "session_activity_items",
        "tenant_id, room_id",
        where="item_id = 'turn' AND status = 'running'",
    )


def downgrade() -> None:
    drop_index_concurrently("ix_session_activity_items_running_turns")

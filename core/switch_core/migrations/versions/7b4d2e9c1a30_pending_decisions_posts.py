"""pending_decisions: posts of files

A person's untagged post of files in an auto-route room is decided like a
text message (`delivery/decision.py`). Its pending row carries what the
decision worker needs to deliver the whole post: `message_key` is the key the
post's own events go under (its group's id, or its one file's id) and
`room_seq` the file that completed it, as before; for a post of several files,
`group_id` is its group and `from_seq` the room row its files are counted from
(`pending_attachment_groups.from_seq`). Both are NULL for a text message and a
post of one file.

Expand only: two nullable columns. A release from before this revision does
not write them, and reads a post's row as the text of its file at
`room_seq`, deciding it as text and delivering it without its files, until
the rollout finishes.

Revision ID: 7b4d2e9c1a30
Revises: b3e7d1a9c4f2
Create Date: 2026-11-30 11:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7b4d2e9c1a30"
down_revision: str | Sequence[str] | None = "b3e7d1a9c4f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

_TABLE = "pending_decisions"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("group_id", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("from_seq", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column(_TABLE, "from_seq")
    op.drop_column(_TABLE, "group_id")

"""an index for clearing a deleted client from the messages it sent

Deleting a row of `clients` sets `sender_client_id` to null on that client's
messages (`fk_messages_sender_client`, ON DELETE SET NULL). Postgres finds
those messages by `(tenant_id, sender_client_id)`, and no index led on that
pair: `uq_messages_sender_client_txn` is partial, covering only rows with a
`client_txn_id`. So each deleted client scanned all of `messages`, about 2.5
seconds a client at 4.9 million rows on staging, where the nightly load test
leaves thousands of clients to delete.

Partial: a message with no sender client is never looked for this way. Built
with `create_index_concurrently`: `messages` is the busiest table and keeps
taking writes while the index builds.

Expand only: a process from before this revision does not need it.

Revision ID: e7a41c9d2b63
Revises: 8c41e7a2d5f3
Create Date: 2026-12-15 00:00:00.000000

"""

from collections.abc import Sequence

from switch_core.db.concurrent_index import (
    create_index_concurrently,
    drop_index_concurrently,
)

revision: str = "e7a41c9d2b63"
down_revision: str | Sequence[str] | None = "8c41e7a2d5f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    create_index_concurrently(
        "ix_messages_tenant_sender_client",
        "messages",
        "tenant_id, sender_client_id",
        where="sender_client_id IS NOT NULL",
    )


def downgrade() -> None:
    drop_index_concurrently("ix_messages_tenant_sender_client")

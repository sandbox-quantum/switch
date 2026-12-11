"""session-activity posts on a platform that cannot edit a sent message

On such a platform (`PlatformAdapter.edits_messages` False, WhatsApp) a turn
has no status message, so `turn_status_posts.external_post_id` becomes
nullable and null means just that. The WhatsApp adapter used to return a
made-up `turn:<turn_id>` reference for the message it never sent; those rows
are set to null, which is what they always were. The update reaches only
WhatsApp bridges' rows, through the primary key's `(tenant_id, bridge_id)`
prefix, so the `ACCESS EXCLUSIVE` lock the column change takes is held while
those few rows change, not through a scan of every bridge's turns.

`turn_status_posts.attention_summary` is what the latest attention post said
there, where it cannot be redrawn, so neither a restart nor the next process
to hold the bridge posts the same problem again.
`approval_request_posts.outcome_posted_at` is set as a settled card's outcome
is replied under it, there, so the reply is made once.

Expand only: an older release never reads the new columns, and the only rows
with no `external_post_id` are WhatsApp's, whose adapter in that release
ignores the reference it is asked to redraw.

The downgrade gives each such row its `turn:<turn_id>` reference back, makes
the column required again and drops the new columns.

Revision ID: 63672a65f361
Revises: c7d2e9a4f816
Create Date: 2026-12-09 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "63672a65f361"
down_revision: str | None = "c7d2e9a4f816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "approval_request_posts",
        sa.Column("outcome_posted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "turn_status_posts", sa.Column("attention_summary", sa.Text(), nullable=True)
    )
    op.alter_column("turn_status_posts", "external_post_id", nullable=True)
    op.execute(
        "UPDATE turn_status_posts AS post SET external_post_id = NULL "
        "FROM collaboration_bridges AS bridge "
        "WHERE bridge.tenant_id = post.tenant_id AND bridge.id = post.bridge_id "
        "AND bridge.type = 'whatsapp' AND post.external_post_id LIKE 'turn:%'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE turn_status_posts AS post "
        "SET external_post_id = 'turn:' || post.turn_id "
        "FROM collaboration_bridges AS bridge "
        "WHERE bridge.tenant_id = post.tenant_id AND bridge.id = post.bridge_id "
        "AND bridge.type = 'whatsapp' AND post.external_post_id IS NULL"
    )
    op.alter_column("turn_status_posts", "external_post_id", nullable=False)
    op.drop_column("turn_status_posts", "attention_summary")
    op.drop_column("approval_request_posts", "outcome_posted_at")

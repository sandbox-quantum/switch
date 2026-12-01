"""index media_blobs on (tenant_id, created_at, id) for the orphaned-file sweep

Retention's sweep for stored files nothing refers to walks a tenant's files
in creation order from where its last pass stopped. Without an index for that
question it read every file of the tenant on every pass whenever nothing was
orphaned, which is the usual case.

Built with `create_index_concurrently`, since `media_blobs` grows with every
upload: writes to the table go on while the index builds. An index already
built by hand under this name is left as it is.

Revision ID: 5a3eb69967ad
Revises: fe9cf47d119d
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

from switch_core.db.concurrent_index import (
    create_index_concurrently,
    drop_index_concurrently,
)

revision: str = "5a3eb69967ad"
down_revision: str | None = "fe9cf47d119d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds an index: an older release goes on serving on the schema it leaves.
expand_only: bool = True

_INDEX = "ix_media_blobs_tenant_created"


def upgrade() -> None:
    create_index_concurrently(_INDEX, "media_blobs", "tenant_id, created_at, id")


def downgrade() -> None:
    drop_index_concurrently(_INDEX)

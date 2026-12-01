"""index media_blobs on (tenant_id, created_at, id) for the orphaned-file sweep

Retention's sweep for stored files nothing refers to walks a tenant's files
in creation order from where its last pass stopped. Without an index for that
question it read every file of the tenant on every pass whenever nothing was
orphaned, which is the usual case.

Not `CONCURRENTLY`, as `b8f2d0c41e57` is not: revisions run in a transaction,
and the index is on small columns, so the build scans `media_blobs` once and
takes as long as that scan, with uploads waiting behind it. On a deployment
with a very large `media_blobs` table, build it by hand first and this
becomes a no-op:

    CREATE INDEX CONCURRENTLY ix_media_blobs_tenant_created
        ON media_blobs (tenant_id, created_at, id);

Revision ID: 5a3eb69967ad
Revises: a7d3e9f1c4b2
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "5a3eb69967ad"
down_revision: str | None = "a7d3e9f1c4b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
# Only adds an index: an older release goes on serving on the schema it leaves.
expand_only: bool = True

_INDEX = "ix_media_blobs_tenant_created"


def upgrade() -> None:
    op.execute(
        f"CREATE INDEX IF NOT EXISTS {_INDEX} ON media_blobs (tenant_id, created_at, id)"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")

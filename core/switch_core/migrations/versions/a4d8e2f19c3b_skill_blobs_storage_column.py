"""Add nullable `data` and `storage` column to `skill_blobs`.

Marked `expand_only`: drops `NOT NULL` on `skill_blobs.data` and adds a
`storage` column defaulting to `'db'`, so older pods can continue reading and
writing database-backed blobs unchanged.

**On locking.** Both column changes are catalog-only. The check constraint
`ck_skill_blobs_storage_data` is added `NOT VALID`, skipping the table scan:
every existing row holds `'db'` with non-null `data`, which satisfies it, and
Postgres enforces it on every row written from then on. Revisions run in one
transaction, so running `VALIDATE CONSTRAINT` here would scan under the
`ACCESS EXCLUSIVE` lock already held by the column changes; validation is left
to a later release.

`downgrade()` refuses while any `'s3'` row exists so an operator cannot drop
the column or restore `NOT NULL` until all blobs have been migrated back to
the database.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "a4d8e2f19c3b"
down_revision: str | None = "f2a7c4e9b815"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.alter_column(
        "skill_blobs",
        "data",
        existing_type=sa.LargeBinary(),
        nullable=True,
    )
    op.add_column(
        "skill_blobs",
        sa.Column(
            "storage",
            sa.Text(),
            nullable=False,
            server_default="db",
        ),
    )
    op.execute(
        "ALTER TABLE skill_blobs "
        "ADD CONSTRAINT ck_skill_blobs_storage_data "
        "CHECK ((storage = 'db' AND data IS NOT NULL) "
        "OR (storage = 's3' AND data IS NULL)) "
        "NOT VALID"
    )


def downgrade() -> None:
    # Migrations run as the table owner and `skill_blobs` does not have
    # `FORCE ROW LEVEL SECURITY`, so this count sees every workspace's rows.
    conn = op.get_bind()
    s3_count = conn.execute(
        sa.text("SELECT COUNT(*) FROM skill_blobs WHERE storage = 's3'")
    ).scalar_one()
    if s3_count > 0:
        raise RuntimeError(
            f"Cannot downgrade skill_blobs while {s3_count} S3-backed blob(s) exist; "
            "run `switch-skill-storage migrate --to database` first."
        )
    op.drop_constraint("ck_skill_blobs_storage_data", "skill_blobs", type_="check")
    op.drop_column("skill_blobs", "storage")
    op.alter_column(
        "skill_blobs",
        "data",
        existing_type=sa.LargeBinary(),
        nullable=False,
    )

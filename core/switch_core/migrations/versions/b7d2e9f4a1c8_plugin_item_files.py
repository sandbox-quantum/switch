"""the files of items Switch keeps for plug-ins

An item of a kept store may now hold files rather than a page: put, replaced
and removed one at a time. `plugin_item_files` holds one row per file, its
bytes in `plugin_blobs` or, where the server has an object store, an object
there; `plugin_uploads` a file on its way in; `plugin_object_deletions` the
objects nothing points at any more, to be deleted in the object store.

The `tenant_isolation` policies are written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. That DDL is a verbatim copy of
`switch_core/db/rls_ddl.py` as it stood when this migration was written.

Expand only: a release from before this revision never reads the new tables.

Revision ID: b7d2e9f4a1c8
Revises: 2ad7638fad12
Create Date: 2026-12-23 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7d2e9f4a1c8"
down_revision: str | None = "2ad7638fad12"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLES = ("plugin_item_files", "plugin_uploads", "plugin_object_deletions")
POLICY_NAME = "tenant_isolation"


def _enable_rls(table: str) -> str:
    return f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'


def _create_policy(table: str) -> str:
    return f"""CREATE POLICY {POLICY_NAME} ON "{table}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""


def _drop_policy(table: str) -> str:
    return f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{table}"'


def _tenant(table: str) -> sa.Column:
    return sa.Column(
        "tenant_id",
        sa.Text(),
        sa.ForeignKey("tenants.id", name=f"fk_{table}_tenant"),
        nullable=False,
    )


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "plugin_item_files",
        _tenant("plugin_item_files"),
        sa.Column("item_id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("labels", postgresql.JSONB(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=True),
        sa.Column("object_key", sa.Text(), nullable=True),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("tenant_id", "item_id", "path"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "sha256"],
            ["plugin_blobs.tenant_id", "plugin_blobs.sha256"],
            name="fk_plugin_item_files_blob",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("size >= 0", name="ck_plugin_item_files_size"),
        sa.CheckConstraint(
            "(sha256 IS NULL) <> (object_key IS NULL)",
            name="ck_plugin_item_files_bytes",
        ),
    )
    op.create_index(
        "ix_plugin_item_files_blob", "plugin_item_files", ["tenant_id", "sha256"]
    )
    op.create_table(
        "plugin_uploads",
        _tenant("plugin_uploads"),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("item_id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("labels", postgresql.JSONB(), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=True),
        sa.Column("sha256", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        _timestamp("created_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint("size >= 0", name="ck_plugin_uploads_size"),
    )
    op.create_index(
        "ix_plugin_uploads_item", "plugin_uploads", ["tenant_id", "item_id"]
    )
    op.create_table(
        "plugin_object_deletions",
        _tenant("plugin_object_deletions"),
        sa.Column("object_key", sa.Text(), nullable=False),
        _timestamp("created_at"),
        sa.PrimaryKeyConstraint("tenant_id", "object_key"),
    )
    for table in TABLES:
        op.execute(_enable_rls(table))
        op.execute(_create_policy(table))


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(_drop_policy(table))
        op.drop_table(table)

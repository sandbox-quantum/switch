"""plug-ins hosted by Switch: the files it keeps for them, and their versions

A plug-in's screens may now be served by Switch itself from an uploaded
package, and its items kept by Switch itself rather than by an outside store.
`plugin_blobs` holds the bytes of every file kept for a workspace's plug-ins,
once per SHA-256; `plugin_files` one row per file of each version of a
plug-in's screens (`owner` `ui:<slug>`) or of an item (`owner` `item:<room
item id>`); `plugin_versions` each uploaded version of a hosted plug-in's
package, by slug, so one can be uploaded before the plug-in is installed.
`plugins` gains `hosted` and `live_version`, which version of its screens is
served, and `kept`, Switch keeping its items.

The `tenant_isolation` policies are written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. That DDL is a verbatim copy of
`switch_core/db/rls_ddl.py` as it stood when this migration was written.

Expand only: a release from before this revision never reads the new tables,
and the new columns have defaults.

Revision ID: c9e2f5a7d314
Revises: 52f9cd717c8f
Create Date: 2026-12-22 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c9e2f5a7d314"
down_revision: str | None = "52f9cd717c8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLES = ("plugin_blobs", "plugin_files", "plugin_versions")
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
        "plugin_blobs",
        _tenant("plugin_blobs"),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        _timestamp("created_at"),
        sa.PrimaryKeyConstraint("tenant_id", "sha256"),
        sa.CheckConstraint("size >= 0", name="ck_plugin_blobs_size"),
    )
    op.create_table(
        "plugin_files",
        _tenant("plugin_files"),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "owner", "version", "path"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "sha256"],
            ["plugin_blobs.tenant_id", "plugin_blobs.sha256"],
            name="fk_plugin_files_blob",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("version >= 1", name="ck_plugin_files_version"),
    )
    op.create_index("ix_plugin_files_blob", "plugin_files", ["tenant_id", "sha256"])
    op.create_table(
        "plugin_versions",
        _tenant("plugin_versions"),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("manifest", postgresql.JSON(), nullable=False),
        sa.Column("files", sa.Integer(), nullable=False),
        sa.Column("bytes", sa.BigInteger(), nullable=False),
        sa.Column("published_by_kind", sa.Text(), nullable=False),
        sa.Column("published_by_id", sa.Text(), nullable=False),
        sa.Column("published_by_name", sa.Text(), nullable=False),
        _timestamp("created_at"),
        sa.PrimaryKeyConstraint("tenant_id", "slug", "version"),
        sa.CheckConstraint("version >= 1", name="ck_plugin_versions_version"),
        sa.CheckConstraint(
            "published_by_kind IN ('user', 'agent')",
            name="ck_plugin_versions_published_by_kind",
        ),
    )
    for table in TABLES:
        op.execute(_enable_rls(table))
        op.execute(_create_policy(table))
    for name in ("hosted", "kept"):
        op.add_column(
            "plugins",
            sa.Column(
                name, sa.Boolean(), nullable=False, server_default=sa.text("false")
            ),
        )
    op.add_column("plugins", sa.Column("live_version", sa.Integer(), nullable=True))


def downgrade() -> None:
    for name in ("live_version", "kept", "hosted"):
        op.drop_column("plugins", name)
    for table in ("plugin_versions", "plugin_files", "plugin_blobs"):
        op.execute(_drop_policy(table))
        op.drop_table(table)

"""optional source archive on hosted plug-in versions

A hosted plug-in package may carry its source under `source/`, kept beside
its built `ui/` so the workspace can later open the live app in the studio.
When an object store bucket is configured, the zipped source is stored there
under `source_object_key`; otherwise it is kept in `plugin_blobs` by
`source_sha256`.

Expand only: every new column is nullable and ignored by older releases.

Revision ID: e3a9c4b1d7f2
Revises: b7d2e9f4a1c8
Create Date: 2026-12-28 10:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3a9c4b1d7f2"
down_revision: str | None = "b7d2e9f4a1c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "plugin_versions", sa.Column("source_object_key", sa.Text(), nullable=True)
    )
    op.add_column(
        "plugin_versions", sa.Column("source_sha256", sa.Text(), nullable=True)
    )
    op.add_column(
        "plugin_versions", sa.Column("source_bytes", sa.BigInteger(), nullable=True)
    )
    op.create_foreign_key(
        "fk_plugin_versions_source_blob",
        "plugin_versions",
        "plugin_blobs",
        ["tenant_id", "source_sha256"],
        ["tenant_id", "sha256"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_plugin_versions_source_blob",
        "plugin_versions",
        ["tenant_id", "source_sha256"],
    )
    op.create_check_constraint(
        "ck_plugin_versions_source_storage",
        "plugin_versions",
        "NOT (source_sha256 IS NOT NULL AND source_object_key IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_plugin_versions_source_bytes",
        "plugin_versions",
        "source_bytes IS NULL OR source_bytes >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_plugin_versions_source_bytes", "plugin_versions", type_="check"
    )
    op.drop_constraint(
        "ck_plugin_versions_source_storage", "plugin_versions", type_="check"
    )
    op.drop_index("ix_plugin_versions_source_blob", table_name="plugin_versions")
    op.drop_constraint(
        "fk_plugin_versions_source_blob", "plugin_versions", type_="foreignkey"
    )
    op.drop_column("plugin_versions", "source_bytes")
    op.drop_column("plugin_versions", "source_sha256")
    op.drop_column("plugin_versions", "source_object_key")

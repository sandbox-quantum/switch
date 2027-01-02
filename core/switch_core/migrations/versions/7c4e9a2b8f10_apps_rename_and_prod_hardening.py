"""Rename plugin tables to app tables and add Phase 1 prod hardening schema.

Renames the `plugin*` tables, constraints, indexes, and columns (`room_items.app_id`,
`public_sandboxes.app_slug`) to their `app*` equivalents, replaces `tenant_of_plugin`
with `tenant_of_app`, and adds the schema required for Phase 1 production release:

- Per-organization and per-workspace Apps rollout toggles (`organizations.apps_enabled`,
  `tenants.apps_enabled`).
- Official app catalog (`official_app_blobs`, `official_app_releases`, `official_app_files`)
  and per-workspace hidden official apps (`hidden_official_apps`, tenant-scoped with RLS).
- App visibility, official provenance/pinning, and operator emergency kill-switch columns
  on `apps`.
- Integrity hash pinning (`app_versions.content_hash`) and strictly monotonic version
  counters (`app_looks.next_version_number`).
- Single-use OIDC handoff exchange code replay protection (`oidc_exchange_nonces`).

Not expand-only: renames existing plugin tables and columns in place.

Revision ID: 7c4e9a2b8f10
Revises: f4b8d1e2a9c3
Create Date: 2027-01-02 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7c4e9a2b8f10"
down_revision: str | None = "f4b8d1e2a9c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = False

POLICY_NAME = "tenant_isolation"
SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANT_OF_APP = f"""CREATE OR REPLACE FUNCTION tenant_of_app(p_app_id text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT tenant_id FROM apps WHERE id = p_app_id$$"""

DROP_TENANT_OF_APP = "DROP FUNCTION IF EXISTS tenant_of_app(text)"

CREATE_TENANT_OF_PLUGIN = f"""CREATE OR REPLACE FUNCTION tenant_of_plugin(p_plugin_id text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT tenant_id FROM plugins WHERE id = p_plugin_id$$"""

DROP_TENANT_OF_PLUGIN = "DROP FUNCTION IF EXISTS tenant_of_plugin(text)"


def _enable_rls(table: str) -> str:
    return f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'


def _create_policy(table: str) -> str:
    return f"""CREATE POLICY {POLICY_NAME} ON "{table}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""


def _drop_policy(table: str) -> str:
    return f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{table}"'


def _rename_constraint(table: str, old: str, new: str) -> None:
    op.execute(f'ALTER TABLE "{table}" RENAME CONSTRAINT "{old}" TO "{new}"')


def _rename_index(old: str, new: str) -> None:
    op.execute(f'ALTER INDEX "{old}" RENAME TO "{new}"')


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    # 1. Rename plugin tables -> app tables and align PK/FK/UQ/CK/index names.
    op.rename_table("plugins", "apps")
    _rename_constraint("apps", "plugins_pkey", "apps_pkey")
    _rename_constraint("apps", "fk_plugins_tenant", "fk_apps_tenant")
    _rename_constraint("apps", "fk_plugins_created_by", "fk_apps_created_by")
    _rename_constraint("apps", "uq_plugins_slug", "uq_apps_slug")
    _rename_constraint("apps", "ck_plugins_slug", "ck_apps_slug")
    _rename_constraint("apps", "ck_plugins_store", "ck_apps_store")

    op.alter_column("room_items", "plugin_id", new_column_name="app_id")
    _rename_constraint("room_items", "fk_room_items_plugin", "fk_room_items_app")

    op.alter_column("public_sandboxes", "plugin_slug", new_column_name="app_slug")

    op.rename_table("plugin_blobs", "app_blobs")
    _rename_constraint("app_blobs", "plugin_blobs_pkey", "app_blobs_pkey")
    _rename_constraint("app_blobs", "fk_plugin_blobs_tenant", "fk_app_blobs_tenant")
    _rename_constraint("app_blobs", "ck_plugin_blobs_size", "ck_app_blobs_size")

    op.rename_table("plugin_files", "app_files")
    _rename_constraint("app_files", "plugin_files_pkey", "app_files_pkey")
    _rename_constraint("app_files", "fk_plugin_files_tenant", "fk_app_files_tenant")
    _rename_constraint("app_files", "fk_plugin_files_blob", "fk_app_files_blob")
    _rename_constraint("app_files", "ck_plugin_files_version", "ck_app_files_version")
    _rename_index("ix_plugin_files_blob", "ix_app_files_blob")

    op.rename_table("plugin_versions", "app_versions")
    _rename_constraint("app_versions", "plugin_versions_pkey", "app_versions_pkey")
    _rename_constraint(
        "app_versions", "fk_plugin_versions_tenant", "fk_app_versions_tenant"
    )
    _rename_constraint(
        "app_versions",
        "fk_plugin_versions_source_blob",
        "fk_app_versions_source_blob",
    )
    _rename_constraint(
        "app_versions", "ck_plugin_versions_version", "ck_app_versions_version"
    )
    _rename_constraint(
        "app_versions",
        "ck_plugin_versions_published_by_kind",
        "ck_app_versions_published_by_kind",
    )
    _rename_constraint(
        "app_versions",
        "ck_plugin_versions_source_storage",
        "ck_app_versions_source_storage",
    )
    _rename_constraint(
        "app_versions",
        "ck_plugin_versions_source_bytes",
        "ck_app_versions_source_bytes",
    )
    _rename_index("ix_plugin_versions_source_blob", "ix_app_versions_source_blob")

    op.rename_table("plugin_item_files", "app_item_files")
    _rename_constraint(
        "app_item_files", "plugin_item_files_pkey", "app_item_files_pkey"
    )
    _rename_constraint(
        "app_item_files", "fk_plugin_item_files_tenant", "fk_app_item_files_tenant"
    )
    _rename_constraint(
        "app_item_files", "fk_plugin_item_files_blob", "fk_app_item_files_blob"
    )
    _rename_constraint(
        "app_item_files", "ck_plugin_item_files_size", "ck_app_item_files_size"
    )
    _rename_constraint(
        "app_item_files", "ck_plugin_item_files_bytes", "ck_app_item_files_bytes"
    )
    _rename_index("ix_plugin_item_files_blob", "ix_app_item_files_blob")

    op.rename_table("plugin_uploads", "app_uploads")
    _rename_constraint("app_uploads", "plugin_uploads_pkey", "app_uploads_pkey")
    _rename_constraint(
        "app_uploads", "fk_plugin_uploads_tenant", "fk_app_uploads_tenant"
    )
    _rename_constraint("app_uploads", "ck_plugin_uploads_size", "ck_app_uploads_size")
    _rename_index("ix_plugin_uploads_item", "ix_app_uploads_item")

    op.rename_table("plugin_object_deletions", "app_object_deletions")
    _rename_constraint(
        "app_object_deletions",
        "plugin_object_deletions_pkey",
        "app_object_deletions_pkey",
    )
    _rename_constraint(
        "app_object_deletions",
        "fk_plugin_object_deletions_tenant",
        "fk_app_object_deletions_tenant",
    )

    op.rename_table("plugin_looks", "app_looks")
    _rename_constraint("app_looks", "plugin_looks_pkey", "app_looks_pkey")
    _rename_constraint("app_looks", "fk_plugin_looks_tenant", "fk_app_looks_tenant")
    _rename_constraint("app_looks", "ck_plugin_looks_cover", "ck_app_looks_cover")

    # 2. Replace tenant_of_plugin lookup with tenant_of_app.
    op.execute(DROP_TENANT_OF_PLUGIN)
    op.execute(CREATE_TENANT_OF_APP)

    # 3. Add rollout toggle columns to organizations and tenants.
    op.add_column(
        "organizations", sa.Column("apps_enabled", sa.Boolean(), nullable=True)
    )
    op.add_column("tenants", sa.Column("apps_enabled", sa.Boolean(), nullable=True))

    # 4. Add official provenance, visibility, and operator kill-switch columns to apps.
    op.add_column("apps", sa.Column("official_slug", sa.Text(), nullable=True))
    op.add_column(
        "apps", sa.Column("official_pinned_version", sa.Integer(), nullable=True)
    )
    op.add_column(
        "apps",
        sa.Column(
            "visibility",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'workspace'"),
        ),
    )
    op.add_column(
        "apps",
        sa.Column(
            "disabled_by_operator",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column("apps", sa.Column("disabled_reason", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_apps_visibility", "apps", "visibility IN ('workspace', 'admins')"
    )

    # 5. Add integrity hash to app_versions and monotonic version counter to app_looks.
    op.add_column("app_versions", sa.Column("content_hash", sa.Text(), nullable=True))
    op.add_column(
        "app_looks",
        sa.Column(
            "next_version_number",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.execute(
        """
        UPDATE app_looks l
        SET next_version_number = GREATEST(
            l.next_version_number,
            COALESCE(
                (SELECT MAX(v.version) + 1 FROM app_versions v
                 WHERE v.tenant_id = l.tenant_id AND v.slug = l.slug),
                1
            )
        )
        """
    )

    # 6. Create global tables for OIDC replay protection and the official app catalog.
    op.create_table(
        "oidc_exchange_nonces",
        sa.Column("jti", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("jti"),
    )
    op.create_index(
        "ix_oidc_exchange_nonces_expires_at",
        "oidc_exchange_nonces",
        ["expires_at"],
    )

    op.create_table(
        "official_app_blobs",
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.PrimaryKeyConstraint("sha256"),
    )

    op.create_table(
        "official_app_releases",
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("manifest", postgresql.JSON(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column(
            "source_sha256",
            sa.Text(),
            sa.ForeignKey(
                "official_app_blobs.sha256",
                name="fk_official_app_releases_source_blob",
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),
        sa.Column(
            "is_current",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        _timestamp("published_at"),
        sa.PrimaryKeyConstraint("slug", "version"),
        sa.CheckConstraint(
            "slug ~ '^[a-z][a-z0-9-]{0,39}$'", name="ck_official_apps_slug"
        ),
        sa.CheckConstraint("version >= 1", name="ck_official_apps_version"),
    )
    op.create_index(
        "ix_official_app_releases_current",
        "official_app_releases",
        ["slug", "is_current"],
    )

    op.create_table(
        "official_app_files",
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("slug", "version", "path"),
        sa.ForeignKeyConstraint(
            ["slug", "version"],
            ["official_app_releases.slug", "official_app_releases.version"],
            name="fk_official_app_files_release",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["sha256"],
            ["official_app_blobs.sha256"],
            name="fk_official_app_files_blob",
            ondelete="RESTRICT",
        ),
    )

    # 7. Create tenant-scoped hidden_official_apps with RLS.
    op.create_table(
        "hidden_official_apps",
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_hidden_official_apps_tenant"),
            nullable=False,
        ),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column(
            "hidden_by",
            sa.Text(),
            sa.ForeignKey(
                "users.id",
                name="fk_hidden_official_apps_hidden_by",
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
        _timestamp("hidden_at"),
        sa.PrimaryKeyConstraint("tenant_id", "slug"),
    )
    op.execute(_enable_rls("hidden_official_apps"))
    op.execute(_create_policy("hidden_official_apps"))

    # 8. Migrate any pending approval requests referencing the old kind.
    op.execute(
        "UPDATE pending_agent_requests SET kind = 'app_version_live' "
        "WHERE kind = 'plugin_version_live'"
    )

    # 9. Align rooms.ix_rooms_sandbox_id with models.py (tenant_id, sandbox_id).
    op.drop_index("ix_rooms_sandbox_id", table_name="rooms")
    op.create_index("ix_rooms_sandbox_id", "rooms", ["tenant_id", "sandbox_id"])


def downgrade() -> None:
    op.drop_index("ix_rooms_sandbox_id", table_name="rooms")
    op.create_index("ix_rooms_sandbox_id", "rooms", ["sandbox_id"])

    op.execute(
        "UPDATE pending_agent_requests SET kind = 'plugin_version_live' "
        "WHERE kind = 'app_version_live'"
    )

    op.execute(_drop_policy("hidden_official_apps"))
    op.drop_table("hidden_official_apps")

    op.drop_table("official_app_files")
    op.drop_index(
        "ix_official_app_releases_current", table_name="official_app_releases"
    )
    op.drop_table("official_app_releases")
    op.drop_table("official_app_blobs")

    op.drop_index(
        "ix_oidc_exchange_nonces_expires_at", table_name="oidc_exchange_nonces"
    )
    op.drop_table("oidc_exchange_nonces")

    op.drop_column("app_looks", "next_version_number")
    op.drop_column("app_versions", "content_hash")

    op.drop_constraint("ck_apps_visibility", "apps", type_="check")
    for col in (
        "disabled_reason",
        "disabled_by_operator",
        "visibility",
        "official_pinned_version",
        "official_slug",
    ):
        op.drop_column("apps", col)

    op.drop_column("tenants", "apps_enabled")
    op.drop_column("organizations", "apps_enabled")

    op.execute(DROP_TENANT_OF_APP)

    _rename_constraint("app_looks", "ck_app_looks_cover", "ck_plugin_looks_cover")
    _rename_constraint("app_looks", "fk_app_looks_tenant", "fk_plugin_looks_tenant")
    _rename_constraint("app_looks", "app_looks_pkey", "plugin_looks_pkey")
    op.rename_table("app_looks", "plugin_looks")

    _rename_constraint(
        "app_object_deletions",
        "fk_app_object_deletions_tenant",
        "fk_plugin_object_deletions_tenant",
    )
    _rename_constraint(
        "app_object_deletions",
        "app_object_deletions_pkey",
        "plugin_object_deletions_pkey",
    )
    op.rename_table("app_object_deletions", "plugin_object_deletions")

    _rename_index("ix_app_uploads_item", "ix_plugin_uploads_item")
    _rename_constraint("app_uploads", "ck_app_uploads_size", "ck_plugin_uploads_size")
    _rename_constraint(
        "app_uploads", "fk_app_uploads_tenant", "fk_plugin_uploads_tenant"
    )
    _rename_constraint("app_uploads", "app_uploads_pkey", "plugin_uploads_pkey")
    op.rename_table("app_uploads", "plugin_uploads")

    _rename_index("ix_app_item_files_blob", "ix_plugin_item_files_blob")
    _rename_constraint(
        "app_item_files", "ck_app_item_files_bytes", "ck_plugin_item_files_bytes"
    )
    _rename_constraint(
        "app_item_files", "ck_app_item_files_size", "ck_plugin_item_files_size"
    )
    _rename_constraint(
        "app_item_files", "fk_app_item_files_blob", "fk_plugin_item_files_blob"
    )
    _rename_constraint(
        "app_item_files", "fk_app_item_files_tenant", "fk_plugin_item_files_tenant"
    )
    _rename_constraint(
        "app_item_files", "app_item_files_pkey", "plugin_item_files_pkey"
    )
    op.rename_table("app_item_files", "plugin_item_files")

    _rename_index("ix_app_versions_source_blob", "ix_plugin_versions_source_blob")
    _rename_constraint(
        "app_versions",
        "ck_app_versions_source_bytes",
        "ck_plugin_versions_source_bytes",
    )
    _rename_constraint(
        "app_versions",
        "ck_app_versions_source_storage",
        "ck_plugin_versions_source_storage",
    )
    _rename_constraint(
        "app_versions",
        "ck_app_versions_published_by_kind",
        "ck_plugin_versions_published_by_kind",
    )
    _rename_constraint(
        "app_versions", "ck_app_versions_version", "ck_plugin_versions_version"
    )
    _rename_constraint(
        "app_versions",
        "fk_app_versions_source_blob",
        "fk_plugin_versions_source_blob",
    )
    _rename_constraint(
        "app_versions", "fk_app_versions_tenant", "fk_plugin_versions_tenant"
    )
    _rename_constraint("app_versions", "app_versions_pkey", "plugin_versions_pkey")
    op.rename_table("app_versions", "plugin_versions")

    _rename_index("ix_app_files_blob", "ix_plugin_files_blob")
    _rename_constraint("app_files", "ck_app_files_version", "ck_plugin_files_version")
    _rename_constraint("app_files", "fk_app_files_blob", "fk_plugin_files_blob")
    _rename_constraint("app_files", "fk_app_files_tenant", "fk_plugin_files_tenant")
    _rename_constraint("app_files", "app_files_pkey", "plugin_files_pkey")
    op.rename_table("app_files", "plugin_files")

    _rename_constraint("app_blobs", "ck_app_blobs_size", "ck_plugin_blobs_size")
    _rename_constraint("app_blobs", "fk_app_blobs_tenant", "fk_plugin_blobs_tenant")
    _rename_constraint("app_blobs", "app_blobs_pkey", "plugin_blobs_pkey")
    op.rename_table("app_blobs", "plugin_blobs")

    op.alter_column("public_sandboxes", "app_slug", new_column_name="plugin_slug")

    _rename_constraint("room_items", "fk_room_items_app", "fk_room_items_plugin")
    op.alter_column("room_items", "app_id", new_column_name="plugin_id")

    _rename_constraint("apps", "ck_apps_store", "ck_plugins_store")
    _rename_constraint("apps", "ck_apps_slug", "ck_plugins_slug")
    _rename_constraint("apps", "uq_apps_slug", "uq_plugins_slug")
    _rename_constraint("apps", "fk_apps_created_by", "fk_plugins_created_by")
    _rename_constraint("apps", "fk_apps_tenant", "fk_plugins_tenant")
    _rename_constraint("apps", "apps_pkey", "plugins_pkey")
    op.rename_table("apps", "plugins")

    op.execute(CREATE_TENANT_OF_PLUGIN)

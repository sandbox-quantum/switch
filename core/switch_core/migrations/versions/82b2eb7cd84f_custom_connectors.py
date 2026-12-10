"""custom connectors: remote MCP servers people add as connectors of their own

`custom_connectors` holds a connector someone added to a workspace, beside the
catalog's: its address, how it signs in, who added it and who sees it, and
what its profile shows. Connections and grants name it by its slug, as they
name a catalog entry. Every switch-core process keeps them in memory and
loads them by binding each workspace that has one, which needs the
twenty-seventh lookup in the exemption from row-level security
(`tenants_with_custom_connectors`). See `db/tenant_lookup.py` for what it
discloses.

The `tenant_isolation` policy is written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. That DDL and the lookup's are verbatim
copies of `switch_core/db/rls_ddl.py` and `switch_core/db/tenant_lookup.py` as
they stood when this migration was written.

Expand only: a release from before this revision never reads the new table.

Revision ID: 82b2eb7cd84f
Revises: c7d2e9a4f816
Create Date: 2026-12-10 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "82b2eb7cd84f"
down_revision: str | None = "c7d2e9a4f816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "custom_connectors"
POLICY_NAME = "tenant_isolation"

ENABLE_RLS = f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY'

CREATE_POLICY = f"""CREATE POLICY {POLICY_NAME} ON "{TABLE}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""

DROP_POLICY = f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"'

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANTS_WITH_CUSTOM_CONNECTORS = f"""CREATE OR REPLACE FUNCTION tenants_with_custom_connectors()
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM custom_connectors ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_CUSTOM_CONNECTORS = (
    "DROP FUNCTION IF EXISTS tenants_with_custom_connectors()"
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_custom_connectors_tenant"),
            nullable=False,
        ),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column(
            "owner_id",
            sa.Text(),
            sa.ForeignKey(
                "users.id", name="fk_custom_connectors_owner", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("audience", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("auth_type", sa.Text(), nullable=False),
        sa.Column("header_name", sa.Text(), nullable=True),
        sa.Column("header_prefix", sa.Text(), nullable=True),
        sa.Column("links", postgresql.JSONB(), nullable=True),
        sa.Column("icon", sa.LargeBinary(), nullable=True),
        sa.Column("icon_mime", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("tenant_id", "slug"),
        sa.UniqueConstraint("slug", name="uq_custom_connectors_slug"),
        sa.CheckConstraint(
            "audience IN ('personal', 'workspace')",
            name="ck_custom_connectors_audience",
        ),
        sa.CheckConstraint(
            "auth_type IN ('oauth', 'api_key', 'none')",
            name="ck_custom_connectors_auth_type",
        ),
        sa.CheckConstraint(
            "(auth_type = 'api_key') = (header_name IS NOT NULL)",
            name="ck_custom_connectors_header",
        ),
        sa.CheckConstraint(
            "(icon IS NULL) = (icon_mime IS NULL)", name="ck_custom_connectors_icon"
        ),
    )
    op.execute(ENABLE_RLS)
    op.execute(CREATE_POLICY)
    op.execute(CREATE_TENANTS_WITH_CUSTOM_CONNECTORS)


def downgrade() -> None:
    op.execute(DROP_TENANTS_WITH_CUSTOM_CONNECTORS)
    op.execute(DROP_POLICY)
    op.drop_table(TABLE)

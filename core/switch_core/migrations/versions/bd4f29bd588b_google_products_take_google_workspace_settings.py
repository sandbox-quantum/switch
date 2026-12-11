"""Google's products take Google Workspace's on/off settings as their own

Google Drive, Docs, Sheets, Slides and Calendar replace Google Workspace. Each
workspace's and each organization's setting on Google Workspace is copied to
the five products that have none of their own, so each keeps the state it had,
and from here on each product is switched on and off by itself.

The product slugs are written out rather than read from the catalog, so what
this copies cannot change with it. It runs as the schema owner, which
row-level security does not restrict, so every workspace's and organization's
rows are seen.

Downgrade leaves the copies: they are ordinary settings, and nothing tells
them from ones an admin saved since.

Expand only: it adds rows, and a release from before this revision reads a
product's own setting the same way.

Revision ID: bd4f29bd588b
Revises: c7d2e9a4f816
Create Date: 2026-12-11 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "bd4f29bd588b"
down_revision: str | None = "c7d2e9a4f816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

PRODUCTS = (
    "google-drive",
    "google-docs",
    "google-sheets",
    "google-slides",
    "google-calendar",
)
PRODUCT_LIST = ", ".join(f"('{product}')" for product in PRODUCTS)


def upgrade() -> None:
    op.execute(
        f"""
        INSERT INTO workspace_service_settings
            (tenant_id, service, enabled, updated_by, updated_at)
        SELECT setting.tenant_id, product.service, setting.enabled,
               setting.updated_by, setting.updated_at
        FROM workspace_service_settings AS setting
        CROSS JOIN (VALUES {PRODUCT_LIST}) AS product (service)
        WHERE setting.service = 'google-workspace'
        ON CONFLICT (tenant_id, service) DO NOTHING
        """
    )
    op.execute(
        f"""
        INSERT INTO organization_service_settings
            (organization_id, service, enabled, locked, updated_by, updated_at)
        SELECT setting.organization_id, product.service, setting.enabled,
               setting.locked, setting.updated_by, setting.updated_at
        FROM organization_service_settings AS setting
        CROSS JOIN (VALUES {PRODUCT_LIST}) AS product (service)
        WHERE setting.service = 'google-workspace'
        ON CONFLICT (organization_id, service) DO NOTHING
        """
    )


def downgrade() -> None:
    pass

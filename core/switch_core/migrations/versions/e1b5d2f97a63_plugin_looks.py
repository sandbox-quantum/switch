"""plug-ins: what a workspace chose for each of them

`plugin_looks` keeps, per workspace and slug, the name, description, tile
colour and cover image a workspace gave a plug-in in place of what its
manifest says, and the settings it filled in for the plug-in's setup.
`plugins` gains `setup`: what the plug-in asks the workspace to fill in.

Expand only: a release from before this revision reads neither the table nor
the column, which has a default.

Revision ID: e1b5d2f97a63
Revises: d7a4c1e86b52
Create Date: 2026-12-22 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e1b5d2f97a63"
down_revision: str | None = "d7a4c1e86b52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "plugin_looks"
POLICY_NAME = "tenant_isolation"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name=f"fk_{TABLE}_tenant"),
            nullable=False,
        ),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("color", sa.Text(), nullable=True),
        sa.Column("cover", sa.Text(), nullable=True),
        sa.Column(
            "cover_version", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "setup",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("tenant_id", "slug"),
        sa.CheckConstraint("cover IN ('own', 'none')", name="ck_plugin_looks_cover"),
    )
    op.execute(f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY')
    op.execute(
        f"""CREATE POLICY {POLICY_NAME} ON "{TABLE}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""
    )
    op.add_column(
        "plugins",
        sa.Column(
            "setup",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("plugins", "setup")
    op.execute(f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"')
    op.drop_table(TABLE)

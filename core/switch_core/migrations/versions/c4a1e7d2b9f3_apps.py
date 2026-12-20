"""apps: web apps installed in a workspace, their room kinds and actions

`apps` holds an app installed in a workspace: its slug and name, the URLs its
web app is served at, the kinds of room only its actions make, the plugins
its rooms keep items in (by slug), its settings, and its actions, each a
version 2 template run with the caller's inputs; `actions` is `json` rather
than `jsonb`, so a template keeps its keys in the order they are written.
Installed by a workspace admin, or from the server's configuration
(`SWITCH_APPS`) in every workspace.

The `tenant_isolation` policy is written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. That DDL is a verbatim copy of
`switch_core/db/rls_ddl.py` as it stood when this migration was written.

Expand only: a release from before this revision never reads the new table.

Revision ID: c4a1e7d2b9f3
Revises: 1700cccdd565
Create Date: 2026-12-19 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c4a1e7d2b9f3"
down_revision: str | None = "1700cccdd565"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "apps"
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


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_apps_tenant"),
            nullable=False,
        ),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("urls", postgresql.JSONB(), nullable=False),
        sa.Column("room_kinds", postgresql.JSONB(), nullable=False),
        sa.Column("plugins", postgresql.JSONB(), nullable=False),
        sa.Column("settings", postgresql.JSONB(), nullable=False),
        sa.Column("actions", postgresql.JSON(), nullable=False),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.id", name="fk_apps_created_by", ondelete="SET NULL"),
            nullable=True,
        ),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_apps_slug"),
        sa.CheckConstraint("slug ~ '^[a-z][a-z0-9-]{0,39}$'", name="ck_apps_slug"),
    )
    op.execute(_enable_rls(TABLE))
    op.execute(_create_policy(TABLE))


def downgrade() -> None:
    op.execute(_drop_policy(TABLE))
    op.drop_table(TABLE)

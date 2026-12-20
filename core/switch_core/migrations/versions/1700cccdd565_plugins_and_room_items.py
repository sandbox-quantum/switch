"""plugins and room items: outside services that keep a room's items

`plugins` holds a service a workspace admin registered to keep one or more
types of item: its address, the secret it shares with Switch (encrypted), and
for each type the instructions agents read and the accesses a pass can grant.
`room_items` holds a pointer to one such item placed in a room: which plugin,
its type, the plugin's own id for it, a title, a small summary and the
revision the plugin last reported. A plugin's change notice arrives over a
public route that names the plugin by id, which needs the twenty-eighth
lookup in the exemption from row-level security (`tenant_of_plugin`), or by
the slug a plugin declared in configuration has in every workspace, which
needs the twenty-ninth (`tenant_of_room_item`): the workspace is the item's.
See `db/tenant_lookup.py` for what they disclose.

The `tenant_isolation` policies are written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. That DDL and the lookup's are verbatim
copies of `switch_core/db/rls_ddl.py` and `switch_core/db/tenant_lookup.py` as
they stood when this migration was written.

Expand only: a release from before this revision never reads the new tables.

Revision ID: 1700cccdd565
Revises: b5d2e8f1c7a4
Create Date: 2026-12-18 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "1700cccdd565"
down_revision: str | None = "b5d2e8f1c7a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLES = ("plugins", "room_items")
POLICY_NAME = "tenant_isolation"

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANT_OF_PLUGIN = f"""CREATE OR REPLACE FUNCTION tenant_of_plugin(p_plugin_id text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT tenant_id FROM plugins WHERE id = p_plugin_id$$"""

DROP_TENANT_OF_PLUGIN = "DROP FUNCTION IF EXISTS tenant_of_plugin(text)"

CREATE_TENANT_OF_ROOM_ITEM = f"""CREATE OR REPLACE FUNCTION tenant_of_room_item(p_item_id text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT tenant_id FROM room_items WHERE id = p_item_id$$"""

DROP_TENANT_OF_ROOM_ITEM = "DROP FUNCTION IF EXISTS tenant_of_room_item(text)"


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
        "plugins",
        _tenant("plugins"),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("encrypted_secret", sa.Text(), nullable=False),
        sa.Column("item_types", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey(
                "users.id", name="fk_plugins_created_by", ondelete="SET NULL"
            ),
            nullable=True,
        ),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_plugins_slug"),
        sa.CheckConstraint("slug ~ '^[a-z][a-z0-9-]{0,39}$'", name="ck_plugins_slug"),
    )
    op.create_table(
        "room_items",
        _tenant("room_items"),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("room_id", sa.Text(), nullable=False),
        sa.Column("plugin_id", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("ref", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", postgresql.JSONB(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey(
                "users.id", name="fk_room_items_created_by", ondelete="SET NULL"
            ),
            nullable=True,
        ),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.UniqueConstraint(
            "tenant_id", "plugin_id", "type", "ref", name="uq_room_items_ref"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "room_id"],
            ["rooms.tenant_id", "rooms.id"],
            name="fk_room_items_room",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "plugin_id"],
            ["plugins.tenant_id", "plugins.id"],
            name="fk_room_items_plugin",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("revision >= 0", name="ck_room_items_revision"),
    )
    op.create_index("ix_room_items_room", "room_items", ["tenant_id", "room_id"])
    for table in TABLES:
        op.execute(_enable_rls(table))
        op.execute(_create_policy(table))
    op.execute(CREATE_TENANT_OF_PLUGIN)
    op.execute(CREATE_TENANT_OF_ROOM_ITEM)


def downgrade() -> None:
    op.execute(DROP_TENANT_OF_ROOM_ITEM)
    op.execute(DROP_TENANT_OF_PLUGIN)
    for table in reversed(TABLES):
        op.execute(_drop_policy(table))
        op.drop_table(table)

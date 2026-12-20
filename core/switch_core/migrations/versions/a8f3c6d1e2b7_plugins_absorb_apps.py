"""plugins absorb apps: one plug-in is the whole bundle

A plug-in becomes everything one installs together: the items an outside
store keeps (`base_url`, `encrypted_secret`, `item_types`, as before), the
screens of its web app (`urls`), the kinds of room it owns and the actions
that make them (`room_kinds`, `actions`), the agents it needs (`agents`) and
its settings (`settings`). Every part is optional, so a plug-in with no store
has no address and no secret.

What `apps` held moves into `plugins`. An app that named exactly one plugin of
its workspace is folded into it: the plug-in keeps its id, so its items, its
passes and the store that names itself by that id carry on, and takes the
app's slug and name where no other plug-in has that slug. Any other app
becomes a plug-in of its own with no store, under the app's id. `apps` is
then dropped.

Not expand only, but no release reads `apps`: it was added on the same
unreleased branch as this revision.

Revision ID: a8f3c6d1e2b7
Revises: c4a1e7d2b9f3
Create Date: 2026-12-20 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a8f3c6d1e2b7"
down_revision: str | None = "c4a1e7d2b9f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = False

POLICY_NAME = "tenant_isolation"


def _jsonb(name: str, default: str) -> sa.Column:
    return sa.Column(
        name, postgresql.JSONB(), nullable=False, server_default=sa.text(default)
    )


# The apps folded into a plug-in: those naming exactly one plugin of their
# workspace, with the plug-in each goes into.
FIND_FOLDED = """
CREATE TEMPORARY TABLE folded_apps ON COMMIT DROP AS
SELECT a.tenant_id, a.id AS app_id, p.id AS plugin_id
FROM apps a
JOIN plugins p ON p.tenant_id = a.tenant_id AND p.slug = (a.plugins ->> 0)
WHERE jsonb_array_length(a.plugins) = 1
"""

FOLD_APPS = """
UPDATE plugins p
SET urls = a.urls,
    room_kinds = a.room_kinds,
    actions = a.actions,
    settings = a.settings,
    name = a.name,
    slug = CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM plugins o
            WHERE o.tenant_id = a.tenant_id AND o.slug = a.slug AND o.id <> p.id
        ) THEN a.slug
        ELSE p.slug
    END,
    updated_at = now()
FROM folded_apps f
JOIN apps a ON a.tenant_id = f.tenant_id AND a.id = f.app_id
WHERE p.tenant_id = f.tenant_id AND p.id = f.plugin_id
"""

# Every other app becomes a plug-in with no store, under its own slug, or
# `<slug>-app` where a plug-in already has that slug.
COPY_OTHER_APPS = """
INSERT INTO plugins (
    tenant_id, id, slug, name, base_url, encrypted_secret, item_types,
    urls, room_kinds, actions, settings, agents, created_by, created_at, updated_at
)
SELECT a.tenant_id, a.id,
       CASE
           WHEN EXISTS (
               SELECT 1 FROM plugins p WHERE p.tenant_id = a.tenant_id AND p.slug = a.slug
           ) THEN left(a.slug, 36) || '-app'
           ELSE a.slug
       END,
       a.name, NULL, NULL, '[]'::jsonb,
       a.urls, a.room_kinds, a.actions, a.settings, '[]'::jsonb,
       a.created_by, a.created_at, a.updated_at
FROM apps a
WHERE NOT EXISTS (
    SELECT 1 FROM folded_apps f WHERE f.tenant_id = a.tenant_id AND f.app_id = a.id
)
"""


def upgrade() -> None:
    op.alter_column("plugins", "base_url", nullable=True)
    op.alter_column("plugins", "encrypted_secret", nullable=True)
    op.add_column("plugins", sa.Column("description", sa.Text(), nullable=True))
    op.add_column("plugins", _jsonb("urls", "'[]'::jsonb"))
    op.add_column("plugins", _jsonb("room_kinds", "'[]'::jsonb"))
    op.add_column(
        "plugins",
        sa.Column(
            "actions",
            postgresql.JSON(),
            nullable=False,
            server_default=sa.text("'[]'::json"),
        ),
    )
    op.add_column("plugins", _jsonb("settings", "'{}'::jsonb"))
    op.add_column("plugins", _jsonb("agents", "'[]'::jsonb"))
    op.create_check_constraint(
        "ck_plugins_store",
        "plugins",
        "(base_url IS NULL) = (encrypted_secret IS NULL)",
    )
    op.execute(FIND_FOLDED)
    op.execute(FOLD_APPS)
    op.execute(COPY_OTHER_APPS)
    op.execute(f'DROP POLICY IF EXISTS {POLICY_NAME} ON "apps"')
    op.drop_table("apps")


def downgrade() -> None:
    """Best effort: each plug-in with screens, room kinds or actions becomes an
    app again (naming itself as its plugin where it keeps a store), and a
    plug-in with no store goes."""
    op.create_table(
        "apps",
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
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_apps_slug"),
        sa.CheckConstraint("slug ~ '^[a-z][a-z0-9-]{0,39}$'", name="ck_apps_slug"),
    )
    op.execute('ALTER TABLE "apps" ENABLE ROW LEVEL SECURITY')
    op.execute(
        f"""CREATE POLICY {POLICY_NAME} ON "apps"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""
    )
    op.execute(
        """
INSERT INTO apps (tenant_id, id, slug, name, urls, room_kinds, plugins, settings,
                  actions, created_by, created_at, updated_at)
SELECT tenant_id, id, slug, name, urls, room_kinds,
       CASE WHEN base_url IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(slug) END,
       settings, actions, created_by, created_at, updated_at
FROM plugins
WHERE urls <> '[]'::jsonb OR room_kinds <> '[]'::jsonb OR actions::text <> '[]'
"""
    )
    op.execute("DELETE FROM plugins WHERE base_url IS NULL")
    op.drop_constraint("ck_plugins_store", "plugins", type_="check")
    for column in (
        "agents",
        "settings",
        "actions",
        "room_kinds",
        "urls",
        "description",
    ):
        op.drop_column("plugins", column)
    op.alter_column("plugins", "encrypted_secret", nullable=False)
    op.alter_column("plugins", "base_url", nullable=False)

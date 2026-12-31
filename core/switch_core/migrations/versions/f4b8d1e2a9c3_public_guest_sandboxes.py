"""Public guest sandboxes, public app config, and agent sandbox isolation.

Adds:
- `plugins.public_config` (JSONB): admin-configured public guest access rules.
- `public_sandboxes`: isolated temporary room bundles for anonymous visitors
  (with tenant RLS policy).
- `users.sandbox_id` & `rooms.sandbox_id`: bind ephemeral guests and their
  rooms strictly to one sandbox.
- `agents.sandbox_isolated`: enforces server-side cross-sandbox isolation on
  shared demo agents.

Expand only: every new column is nullable or has a server default, and older
releases ignore the new table and columns.

Revision ID: f4b8d1e2a9c3
Revises: e3a9c4b1d7f2
Create Date: 2026-12-31 15:25:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f4b8d1e2a9c3"
down_revision: str | None = "e3a9c4b1d7f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "public_sandboxes"
POLICY_NAME = "tenant_isolation"

ENABLE_RLS = f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY'
CREATE_POLICY = f"""CREATE POLICY {POLICY_NAME} ON "{TABLE}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""
DROP_POLICY = f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"'


def upgrade() -> None:
    op.add_column(
        "plugins",
        sa.Column(
            "public_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column("users", sa.Column("sandbox_id", sa.Text(), nullable=True))
    op.create_index("ix_users_sandbox_id", "users", ["sandbox_id"])

    op.add_column("rooms", sa.Column("sandbox_id", sa.Text(), nullable=True))
    op.create_index("ix_rooms_sandbox_id", "rooms", ["sandbox_id"])

    op.add_column(
        "agents",
        sa.Column(
            "sandbox_isolated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )

    op.create_table(
        TABLE,
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_public_sandboxes_tenant"),
            nullable=False,
        ),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("plugin_slug", sa.Text(), nullable=False),
        sa.Column(
            "created_by_user_id",
            sa.Text(),
            sa.ForeignKey(
                "users.id",
                name="fk_public_sandboxes_created_by",
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
        sa.Column(
            "max_rooms",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("6"),
        ),
        sa.Column(
            "max_guests",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("5"),
        ),
        sa.Column(
            "last_active_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.UniqueConstraint("id", name="uq_public_sandboxes_id"),
    )
    op.create_index(
        "ix_public_sandboxes_tenant_slug",
        TABLE,
        ["tenant_id", "plugin_slug"],
    )
    op.create_index(
        "ix_public_sandboxes_expires_at",
        TABLE,
        ["expires_at"],
    )
    op.execute(ENABLE_RLS)
    op.execute(CREATE_POLICY)


def downgrade() -> None:
    op.execute(DROP_POLICY)
    op.drop_index("ix_public_sandboxes_expires_at", table_name=TABLE)
    op.drop_index("ix_public_sandboxes_tenant_slug", table_name=TABLE)
    op.drop_table(TABLE)
    op.drop_column("agents", "sandbox_isolated")
    op.drop_index("ix_rooms_sandbox_id", table_name="rooms")
    op.drop_column("rooms", "sandbox_id")
    op.drop_index("ix_users_sandbox_id", table_name="users")
    op.drop_column("users", "sandbox_id")
    op.drop_column("plugins", "public_config")

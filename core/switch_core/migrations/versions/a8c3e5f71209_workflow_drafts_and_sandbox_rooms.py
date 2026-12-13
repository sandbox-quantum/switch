"""Add workflow_drafts table and rooms.workflow_id / rooms.is_sandbox columns.

Supports Switch Workflows (Spotlight Canvas): tenant-scoped workflow drafts,
live workflows, and sandbox forks backed by real Switch rooms (`is_sandbox=true`
during testing, promoted in-place to `is_sandbox=false` on Go Live).

Marked `expand_only`: a new table plus nullable / server-defaulted columns on
`rooms`, so a rolling deploy can serve old and new releases side by side.

The row-level-security DDL is a verbatim copy of `switch_core/db/rls_ddl.py`
as it stood when this migration was written.

Revision ID: a8c3e5f71209
Revises: d9e4f1a2b3c4
Create Date: 2026-12-12 19:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a8c3e5f71209"
down_revision: str | Sequence[str] | None = "d9e4f1a2b3c4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

REQUIRE_TENANT_FUNCTION_NAME = "require_tenant_id"
POLICY_NAME = "tenant_isolation"
TABLE = "workflow_drafts"
_PREDICATE = f'"tenant_id" = (SELECT {REQUIRE_TENANT_FUNCTION_NAME}())'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column(
            "lifecycle",
            sa.Text(),
            nullable=False,
            server_default="draft",
        ),
        sa.Column(
            "revision",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("parent_workflow_id", sa.Text(), nullable=True),
        sa.Column("source_template_id", sa.Text(), nullable=True),
        sa.Column(
            "spec_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("compiled_yaml", sa.Text(), nullable=False),
        sa.Column("group_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "tenant_id", name="uq_workflow_drafts_id_tenant"),
        sa.CheckConstraint(
            "lifecycle IN ('draft', 'live', 'sandbox_fork', 'archived')",
            name="ck_workflow_drafts_lifecycle",
        ),
        sa.CheckConstraint(
            "revision >= 1",
            name="ck_workflow_drafts_revision_positive",
        ),
        sa.CheckConstraint(
            "parent_workflow_id <> id",
            name="ck_workflow_drafts_no_self_parent",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_workflow_drafts_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name="fk_workflow_drafts_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "group_id"],
            ["room_groups.tenant_id", "room_groups.id"],
            name="fk_workflow_drafts_group",
            ondelete="SET NULL (group_id)",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "parent_workflow_id"],
            ["workflow_drafts.tenant_id", "workflow_drafts.id"],
            name="fk_workflow_drafts_parent",
            ondelete="SET NULL (parent_workflow_id)",
        ),
    )
    op.create_index("ix_workflow_drafts_tenant_id", TABLE, ["tenant_id"])
    op.create_index(
        "ix_workflow_drafts_tenant_owner_lifecycle",
        TABLE,
        ["tenant_id", "owner_id", "lifecycle"],
    )
    op.create_index(
        "ix_workflow_drafts_parent_workflow_id",
        TABLE,
        ["parent_workflow_id"],
    )
    op.execute(f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY')
    op.execute(
        f'CREATE POLICY {POLICY_NAME} ON "{TABLE}"\n'
        f"    FOR ALL\n"
        f"    USING ({_PREDICATE})\n"
        f"    WITH CHECK ({_PREDICATE})"
    )

    op.add_column("rooms", sa.Column("workflow_id", sa.Text(), nullable=True))
    op.add_column(
        "rooms",
        sa.Column(
            "is_sandbox",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )
    op.create_index("ix_rooms_workflow_id", "rooms", ["workflow_id"])
    op.create_foreign_key(
        "fk_rooms_workflow",
        "rooms",
        TABLE,
        ["tenant_id", "workflow_id"],
        ["tenant_id", "id"],
        ondelete="SET NULL (workflow_id)",
    )


def downgrade() -> None:
    op.drop_constraint("fk_rooms_workflow", "rooms", type_="foreignkey")
    op.drop_index("ix_rooms_workflow_id", table_name="rooms")
    op.drop_column("rooms", "is_sandbox")
    op.drop_column("rooms", "workflow_id")

    op.execute(f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"')
    op.drop_index("ix_workflow_drafts_parent_workflow_id", table_name=TABLE)
    op.drop_index("ix_workflow_drafts_tenant_owner_lifecycle", table_name=TABLE)
    op.drop_index("ix_workflow_drafts_tenant_id", table_name=TABLE)
    op.drop_table(TABLE)

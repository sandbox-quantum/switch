"""room-level reviewer roles and reviewer-scoped approval requests

Adds the `room_reviewers` table for assigning human reviewers to named
room-level roles and adds optional reviewer scoping columns on
`approval_requests` (`approver_role`, `allowed_approver_ids`,
`exclude_requester`, `requester_user_id`).

Expand only: every new column has a default or is nullable.

Revision ID: f4b8d2e1a9c3
Revises: e3a9c4b1d7f2
Create Date: 2026-12-29 16:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f4b8d2e1a9c3"
down_revision: str | None = "e3a9c4b1d7f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

REQUIRE_TENANT_FUNCTION_NAME = "require_tenant_id"
POLICY_NAME = "tenant_isolation"
TABLE = "room_reviewers"
_PREDICATE = f'"tenant_id" = (SELECT {REQUIRE_TENANT_FUNCTION_NAME}())'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("room_id", sa.Text(), nullable=False),
        sa.Column("role_name", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("granted_by", sa.Text(), nullable=True),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("tenant_id", "room_id", "role_name", "user_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_room_reviewers_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "room_id"],
            ["rooms.tenant_id", "rooms.id"],
            name="fk_room_reviewers_room",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_room_reviewers_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["granted_by"],
            ["users.id"],
            name="fk_room_reviewers_granted_by",
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "ix_room_reviewers_room_role",
        TABLE,
        ["tenant_id", "room_id", "role_name"],
    )
    op.execute(f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY')
    op.execute(
        f'CREATE POLICY {POLICY_NAME} ON "{TABLE}"\n'
        f"    FOR ALL\n"
        f"    USING ({_PREDICATE})\n"
        f"    WITH CHECK ({_PREDICATE})"
    )

    op.add_column(
        "approval_requests",
        sa.Column("approver_role", sa.Text(), nullable=True),
    )
    op.add_column(
        "approval_requests",
        sa.Column(
            "allowed_approver_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "approval_requests",
        sa.Column(
            "exclude_requester",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "approval_requests",
        sa.Column("requester_user_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("approval_requests", "requester_user_id")
    op.drop_column("approval_requests", "exclude_requester")
    op.drop_column("approval_requests", "allowed_approver_ids")
    op.drop_column("approval_requests", "approver_role")
    op.execute(f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"')
    op.drop_index("ix_room_reviewers_room_role", table_name=TABLE)
    op.drop_table(TABLE)

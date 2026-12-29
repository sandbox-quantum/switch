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


def upgrade() -> None:
    op.create_table(
        "room_reviewers",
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
        "room_reviewers",
        ["tenant_id", "room_id", "role_name"],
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
    op.drop_index("ix_room_reviewers_room_role", table_name="room_reviewers")
    op.drop_table("room_reviewers")

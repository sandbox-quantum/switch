"""Record which external user bridged a room so ownership backfills on link

A nullable `created_by_external_user_id` column on `rooms` stores the platform
user id (matching `external_users.external_user_id` on `rooms.bridge_id`) of
the external account that brought Switch into an auto-bridged channel. When
that account confirms its link to a Switch user, any ownerless rooms it bridged
in the workspace are assigned to them automatically.

Expand only: adds a nullable column and a partial index; older releases ignore
both.

Revision ID: c9e4f2a7b813
Revises: b7d2e9f4a1c8
Create Date: 2026-12-28 17:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9e4f2a7b813"
down_revision: str | Sequence[str] | None = "b7d2e9f4a1c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "rooms",
        sa.Column("created_by_external_user_id", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_rooms_ownerless_created_by_external_user",
        "rooms",
        ["tenant_id", "bridge_id", "created_by_external_user_id"],
        postgresql_where=sa.text(
            "owner_id IS NULL AND created_by_external_user_id IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_rooms_ownerless_created_by_external_user", table_name="rooms")
    op.drop_column("rooms", "created_by_external_user_id")

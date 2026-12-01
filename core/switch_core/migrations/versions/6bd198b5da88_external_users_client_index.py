"""an index for reading a room's people through its memberships

`GET /rooms` names each room's people by joining the rooms' memberships to
`external_users` on the member's client (`RoomStore.external_user_names_by_room`).
`external_users` had no index on `client_id`, so that join scanned a bridge's
whole directory. This adds one.

Expand only: a process from before this revision does not need it.

Revision ID: 6bd198b5da88
Revises: a7d3e9f1c4b2
Create Date: 2026-12-01 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "6bd198b5da88"
down_revision: str | Sequence[str] | None = "a7d3e9f1c4b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.create_index(
        "ix_external_users_client_id", "external_users", ["client_id", "tenant_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_external_users_client_id", table_name="external_users")

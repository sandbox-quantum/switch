"""channel invitations: people invited into a channel joined by invitation only

`channel_invitations` holds each person invited into a room's channel on a
platform that lets nobody be put in one, such as a WhatsApp group, joined by
invite link alone. The bridge approves a request to join only from someone
invited here, counts an invited person as in the channel until the invitation
lapses, and remembers who Switch removed, since WhatsApp never lets them back
in by link.

The `tenant_isolation` policy is written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. The DDL is a verbatim copy of
`switch_core/db/rls_ddl.py` as it stood when this migration was written.

Expand only: a release from before this revision never reads the table.

Revision ID: b7e2d4c1a9f3
Revises: a4d8e2f19c3b
Create Date: 2026-12-16 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e2d4c1a9f3"
down_revision: str | None = "a4d8e2f19c3b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "channel_invitations"
POLICY_NAME = "tenant_isolation"
ENABLE_RLS = f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY'
CREATE_POLICY = f"""CREATE POLICY {POLICY_NAME} ON "{TABLE}"
    FOR ALL
    USING ("tenant_id" = (SELECT require_tenant_id()))
    WITH CHECK ("tenant_id" = (SELECT require_tenant_id()))"""
DROP_POLICY = f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("room_id", sa.Text(), nullable=False),
        sa.Column("external_user_id", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("room_id", "external_user_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_channel_invitations_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "room_id"],
            ["rooms.tenant_id", "rooms.id"],
            name="fk_channel_invitations_room",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "external_user_id"],
            ["external_users.tenant_id", "external_users.id"],
            name="fk_channel_invitations_external_user",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_channel_invitations_tenant_id", TABLE, ["tenant_id"])
    op.create_index("ix_channel_invitations_expires_at", TABLE, ["expires_at"])
    op.execute(ENABLE_RLS)
    op.execute(CREATE_POLICY)


def downgrade() -> None:
    op.execute(DROP_POLICY)
    op.drop_index("ix_channel_invitations_expires_at", table_name=TABLE)
    op.drop_index("ix_channel_invitations_tenant_id", table_name=TABLE)
    op.drop_table(TABLE)

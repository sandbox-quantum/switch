"""card answers: a card pressed in Switch's own chats

`card_answers` records the press that answered an agent's card from Switch
Console or the web dashboard, keyed by the card's message, so a card takes one
answer there as it does on a messaging app (`bridge_message_map.card_answer`).
A row goes with the card's message; the person's id is cleared with their
account.

The `tenant_isolation` policy is written out below rather than inherited,
because `265ed188ad6f` installed the policies as they stood then and a table
added afterwards has to bring its own. The DDL is a verbatim copy of
`switch_core/db/rls_ddl.py` as it stood when this migration was written.

Expand only: a release from before this revision never reads the new table.

Revision ID: c7d2e9a4f816
Revises: e6b3d9a2c418
Create Date: 2026-12-09 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7d2e9a4f816"
down_revision: str | None = "e6b3d9a2c418"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

TABLE = "card_answers"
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
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_card_answers_tenant"),
            nullable=False,
        ),
        sa.Column("card_message_id", sa.Text(), nullable=False),
        sa.Column(
            "answered_by_user_id",
            sa.Text(),
            sa.ForeignKey("users.id", name="fk_card_answers_user", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("card_message_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "card_message_id"],
            ["messages.tenant_id", "messages.id"],
            name="fk_card_answers_message",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_card_answers_tenant_id", TABLE, ["tenant_id"])
    op.execute(ENABLE_RLS)
    op.execute(CREATE_POLICY)


def downgrade() -> None:
    op.execute(DROP_POLICY)
    op.drop_table(TABLE)

"""pending agent requests: persist held agent changes and deletions across pods

Agent-initiated changes (`!agent-change <name> confirm`) and deletions
(`!delete-agent <name> confirm`) previously lived in process memory, so on a
multi-pod deployment a confirmation handled by a different pod saw "no change
is waiting". Storing them in Postgres lets any pod confirm or drop a request
and preserves pending holds across restarts.

Marked `expand_only`: a new table, which a process from before it never reads,
so a rolling deploy can run old and new side by side.

The row-level-security DDL is a verbatim copy of `switch_core/db/rls_ddl.py`
as it stood when this migration was written, copied rather than imported for
the reason `265ed188ad6f` gives.

Revision ID: f4b9c2e8a3d1
Revises: e7a2c9f4b816
Create Date: 2026-12-03 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f4b9c2e8a3d1"
down_revision: str | Sequence[str] | None = "e7a2c9f4b816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

REQUIRE_TENANT_FUNCTION_NAME = "require_tenant_id"
POLICY_NAME = "tenant_isolation"
TABLE = "pending_agent_requests"
_PREDICATE = f'"tenant_id" = (SELECT {REQUIRE_TENANT_FUNCTION_NAME}())'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("room_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("target_key", sa.Text(), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "room_id",
            "kind",
            "target_key",
            name="pk_pending_agent_requests",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_pending_agent_requests_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "room_id"],
            ["rooms.tenant_id", "rooms.id"],
            name="fk_pending_agent_requests_room",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_pending_agent_requests_tenant_id", TABLE, ["tenant_id"])
    op.create_index("ix_pending_agent_requests_expires_at", TABLE, ["expires_at"])
    op.execute(f'ALTER TABLE "{TABLE}" ENABLE ROW LEVEL SECURITY')
    op.execute(
        f'CREATE POLICY {POLICY_NAME} ON "{TABLE}"\n'
        f"    FOR ALL\n"
        f"    USING ({_PREDICATE})\n"
        f"    WITH CHECK ({_PREDICATE})"
    )


def downgrade() -> None:
    op.execute(f'DROP POLICY IF EXISTS {POLICY_NAME} ON "{TABLE}"')
    op.drop_index("ix_pending_agent_requests_expires_at", table_name=TABLE)
    op.drop_index("ix_pending_agent_requests_tenant_id", table_name=TABLE)
    op.drop_table(TABLE)

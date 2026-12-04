"""agent change lapses: mark a held change as expired, and find workspaces with one due

A change an agent asks for that its owner did not answer in time used to
vanish. Now its notice is edited to say it expired and offers to reopen it,
so the row stays and `lapsed_at` records that the sweep has claimed and
announced it. A reopened request clears it again.

The sweep runs on one process and binds only the workspaces with a change due,
which needs the twenty-fifth lookup in the exemption from row-level security
(`tenants_with_agent_changes_lapsed`). See `db/tenant_lookup.py` for what it
discloses. Its DDL below is a verbatim copy of `switch_core/db/tenant_lookup.py`
as it stood when this migration was written, copied rather than imported so a
later edit cannot change what this revision means.

A change that had already expired when this revision runs is marked as
claimed (`lapsed_at = expires_at`), so the sweep never announces requests that
went unanswered before the release: their rooms moved on long ago, and their
rows predate the fields the new notice text needs.

Expand only: a nullable column a process from before this revision never
reads, and a function it never calls.

Revision ID: b8d3f1a6c2e4
Revises: f4b9c2e8a3d1
Create Date: 2026-12-04 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8d3f1a6c2e4"
down_revision: str | Sequence[str] | None = "f4b9c2e8a3d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANTS_WITH_AGENT_CHANGES_LAPSED = f"""CREATE OR REPLACE FUNCTION tenants_with_agent_changes_lapsed(p_now text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM pending_agent_requests WHERE kind = 'change' AND lapsed_at IS NULL AND expires_at <= p_now::timestamptz ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_AGENT_CHANGES_LAPSED = (
    "DROP FUNCTION IF EXISTS tenants_with_agent_changes_lapsed(text)"
)

BACKFILL_LAPSED_AT = (
    "UPDATE pending_agent_requests SET lapsed_at = expires_at "
    "WHERE kind = 'change' AND expires_at <= now()"
)


def upgrade() -> None:
    op.add_column(
        "pending_agent_requests",
        sa.Column("lapsed_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Runs as the schema owner, which row-level security does not restrict, so
    # every tenant's rows are seen.
    op.execute(BACKFILL_LAPSED_AT)
    op.execute(CREATE_TENANTS_WITH_AGENT_CHANGES_LAPSED)


def downgrade() -> None:
    op.execute(DROP_TENANTS_WITH_AGENT_CHANGES_LAPSED)
    op.drop_column("pending_agent_requests", "lapsed_at")

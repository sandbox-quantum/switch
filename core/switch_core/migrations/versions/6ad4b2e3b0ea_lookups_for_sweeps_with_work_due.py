"""the lookups that tell each background sweep which workspaces have work due

Six sweeps bound every tenant in turn to find the few with work: the
multi-file post sweep, the runtime-state sweep and the erasure loop every
five seconds on every process, agent-event retention every minute on every
process, and approval expiry and room schedules on one process. This adds
the nineteenth to the twenty-fourth lookups to the exemption from row-level
security, one per sweep, so each binds only the workspaces with something
due. See `db/tenant_lookup.py` for what they disclose.

The DDL below is a verbatim copy of `switch_core/db/tenant_lookup.py` as it
stood when this migration was written, copied rather than imported so a later
edit cannot change what this revision means.

The two lookups that name no tenant and run every five seconds, due
attachment groups and runtime states that are not idle, each get an index
that answers them.

Expand only: a process from before this revision never calls them.

Revision ID: 6ad4b2e3b0ea
Revises: 5f2c8e1a9d47
Create Date: 2026-11-30 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6ad4b2e3b0ea"
down_revision: str | Sequence[str] | None = "5f2c8e1a9d47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANTS_WITH_DUE_ATTACHMENT_GROUPS = f"""CREATE OR REPLACE FUNCTION tenants_with_due_attachment_groups()
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM pending_attachment_groups WHERE deadline <= now() ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_DUE_ATTACHMENT_GROUPS = (
    "DROP FUNCTION IF EXISTS tenants_with_due_attachment_groups()"
)

CREATE_TENANTS_WITH_ACTIVE_RUNTIME_STATES = f"""CREATE OR REPLACE FUNCTION tenants_with_active_runtime_states()
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM agent_runtime_states WHERE state <> 'idle' ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_ACTIVE_RUNTIME_STATES = (
    "DROP FUNCTION IF EXISTS tenants_with_active_runtime_states()"
)

CREATE_TENANTS_WITH_OPEN_ERASURES = f"""CREATE OR REPLACE FUNCTION tenants_with_open_erasures()
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM person_erasures WHERE state IN ('queued', 'running') ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_OPEN_ERASURES = "DROP FUNCTION IF EXISTS tenants_with_open_erasures()"

CREATE_TENANTS_WITH_AGENT_EVENTS_BEFORE = f"""CREATE OR REPLACE FUNCTION tenants_with_agent_events_before(p_cutoff text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT tenant_id FROM agent_events WHERE created_at < p_cutoff::timestamptz UNION SELECT tenant_id FROM agent_position_tickets WHERE created_at < p_cutoff::timestamptz ORDER BY 1$$"""

DROP_TENANTS_WITH_AGENT_EVENTS_BEFORE = (
    "DROP FUNCTION IF EXISTS tenants_with_agent_events_before(text)"
)

CREATE_TENANTS_WITH_APPROVALS_DUE = f"""CREATE OR REPLACE FUNCTION tenants_with_approvals_due(p_now text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM approval_requests WHERE state = 'open' AND expires_at IS NOT NULL AND expires_at <= p_now::timestamptz ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_APPROVALS_DUE = (
    "DROP FUNCTION IF EXISTS tenants_with_approvals_due(text)"
)

CREATE_TENANTS_WITH_ROOM_SCHEDULES_DUE = f"""CREATE OR REPLACE FUNCTION tenants_with_room_schedules_due(p_now text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM room_schedules WHERE paused IS false AND next_run_at IS NOT NULL AND next_run_at <= p_now::timestamptz ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_ROOM_SCHEDULES_DUE = (
    "DROP FUNCTION IF EXISTS tenants_with_room_schedules_due(text)"
)

_CREATE = (
    CREATE_TENANTS_WITH_DUE_ATTACHMENT_GROUPS,
    CREATE_TENANTS_WITH_ACTIVE_RUNTIME_STATES,
    CREATE_TENANTS_WITH_OPEN_ERASURES,
    CREATE_TENANTS_WITH_AGENT_EVENTS_BEFORE,
    CREATE_TENANTS_WITH_APPROVALS_DUE,
    CREATE_TENANTS_WITH_ROOM_SCHEDULES_DUE,
)

_DROP = (
    DROP_TENANTS_WITH_DUE_ATTACHMENT_GROUPS,
    DROP_TENANTS_WITH_ACTIVE_RUNTIME_STATES,
    DROP_TENANTS_WITH_OPEN_ERASURES,
    DROP_TENANTS_WITH_AGENT_EVENTS_BEFORE,
    DROP_TENANTS_WITH_APPROVALS_DUE,
    DROP_TENANTS_WITH_ROOM_SCHEDULES_DUE,
)


def upgrade() -> None:
    # The two lookups that name no tenant and run every five seconds get an
    # index that answers them, so they do not scan their tables.
    op.create_index(
        "ix_pending_attachment_groups_due",
        "pending_attachment_groups",
        ["deadline", "tenant_id"],
    )
    op.create_index(
        "ix_agent_runtime_states_not_idle",
        "agent_runtime_states",
        ["tenant_id"],
        postgresql_where=sa.text("state <> 'idle'"),
    )
    for statement in _CREATE:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DROP:
        op.execute(statement)
    op.drop_index("ix_agent_runtime_states_not_idle", table_name="agent_runtime_states")
    op.drop_index(
        "ix_pending_attachment_groups_due", table_name="pending_attachment_groups"
    )

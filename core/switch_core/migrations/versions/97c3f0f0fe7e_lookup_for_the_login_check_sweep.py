"""the lookup that tells the hosted sweep which workspaces have login checks to sweep

The hosted sweep's login-check pass (`sweep_login_checks`) ran with no tenant
bound and updated `agent_controller_operations` directly. Row-level security
refuses that as soon as a row matches, so on a box cluster every pass failed
with "app.tenant_id is not set on this session" once a finished check still
carried its sealed login, and the box update pass after it never ran. This
adds the twenty-fifth lookup to the exemption from row-level security, so the
sweep binds each workspace with a check to expire or cut, and only those. See
`db/tenant_lookup.py` for what it discloses.

The DDL below is a verbatim copy of `switch_core/db/tenant_lookup.py` as it
stood when this migration was written, copied rather than imported so a later
edit cannot change what this revision means.

Expand only: a process from before this revision never calls it.

Revision ID: 97c3f0f0fe7e
Revises: a9c4e2f7b1d3
Create Date: 2026-12-03 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "97c3f0f0fe7e"
down_revision: str | Sequence[str] | None = "a9c4e2f7b1d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP = f"""CREATE OR REPLACE FUNCTION tenants_with_login_checks_to_sweep(p_kind text, p_cutoff text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM agent_controller_operations WHERE kind = p_kind AND ((state IN ('pending', 'claimed') AND created_at < p_cutoff::timestamptz) OR (state NOT IN ('pending', 'claimed') AND params ? 'sealed')) ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP = (
    "DROP FUNCTION IF EXISTS tenants_with_login_checks_to_sweep(text, text)"
)


def upgrade() -> None:
    op.execute(CREATE_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP)


def downgrade() -> None:
    op.execute(DROP_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP)

"""login check sweep lookup: find workspaces with a login check to expire or cut

The hosted sweep's login-check upkeep expires checks left open and cuts the
sealed login from finished ones, on every controller of every workspace. It
ran on a session with no tenant bound, which the restricted runtime role's
row-level security refuses to write through as soon as a row matches. It now
binds each workspace with such a check in turn, which needs the twenty-sixth
lookup in the exemption from row-level security
(`tenants_with_login_checks_to_sweep`). See `db/tenant_lookup.py` for what it
discloses. Its DDL below is a verbatim copy of `switch_core/db/tenant_lookup.py`
as it stood when this migration was written, copied rather than imported so a
later edit cannot change what this revision means.

Expand only: a function a process from before this revision never calls.

Revision ID: 038de743f2c5
Revises: b8d3f1a6c2e4
Create Date: 2026-12-04 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "038de743f2c5"
down_revision: str | Sequence[str] | None = "b8d3f1a6c2e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP = f"""CREATE OR REPLACE FUNCTION tenants_with_login_checks_to_sweep(p_kind text, p_created_before text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT DISTINCT tenant_id FROM agent_controller_operations WHERE kind = p_kind AND ((state IN ('pending', 'claimed') AND created_at < p_created_before::timestamptz) OR (state NOT IN ('pending', 'claimed') AND params ? 'sealed')) ORDER BY tenant_id$$"""

DROP_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP = (
    "DROP FUNCTION IF EXISTS tenants_with_login_checks_to_sweep(text, text)"
)


def upgrade() -> None:
    op.execute(CREATE_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP)


def downgrade() -> None:
    op.execute(DROP_TENANTS_WITH_LOGIN_CHECKS_TO_SWEEP)

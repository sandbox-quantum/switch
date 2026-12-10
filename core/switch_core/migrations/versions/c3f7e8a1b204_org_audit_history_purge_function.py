"""org_audit_history_purge_function: purge organization audit logs older than 5 years

Organization audit logs (`organization_audit_events`) hold names and invitation
emails and were previously never purged. This installs
`purge_expired_organization_audit_history()`: a `SECURITY DEFINER` function
owned by the schema owner that takes no arguments and deletes rows older than
1825 days (5 years).

Expand only: a release from before this revision never calls the function.

Revision ID: c3f7e8a1b204
Revises: a7d3e91c4b62
Create Date: 2026-12-10 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c3f7e8a1b204"
down_revision: str | None = "a7d3e91c4b62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

CREATE_ORG_AUDIT_PURGE_FUNCTION = """
CREATE OR REPLACE FUNCTION purge_expired_organization_audit_history()
    RETURNS TABLE (purged_organization_id text, purged_rows bigint)
    LANGUAGE sql VOLATILE SECURITY DEFINER
    SET search_path = pg_catalog, public, pg_temp
AS $$
WITH purged AS (
    DELETE FROM organization_audit_events
    WHERE occurred_at < now() - interval '1825 days'
    RETURNING organization_id
)
SELECT purged.organization_id, count(*) FROM purged
GROUP BY purged.organization_id ORDER BY purged.organization_id
$$
"""

REVOKE_FROM_PUBLIC = (
    "REVOKE EXECUTE ON FUNCTION purge_expired_organization_audit_history() FROM PUBLIC"
)

DROP_ORG_AUDIT_PURGE_FUNCTION = (
    "DROP FUNCTION IF EXISTS purge_expired_organization_audit_history()"
)


def upgrade() -> None:
    op.execute(CREATE_ORG_AUDIT_PURGE_FUNCTION)
    op.execute(REVOKE_FROM_PUBLIC)


def downgrade() -> None:
    op.execute(DROP_ORG_AUDIT_PURGE_FUNCTION)

"""the lookup that says whether an organization's name is taken

Creating an organization is refused when another already has the name, and
its creator is in no organization yet, so the read needs nothing bound. This
adds the twenty-seventh lookup to the exemption from row-level security,
`organizations_named`. See `db/tenant_lookup.py` for what it discloses.

The DDL below is a verbatim copy of `switch_core/db/tenant_lookup.py` as it
stood when this migration was written, copied rather than imported so a later
edit cannot change what this revision means.

Revision ID: c9a1e4f7b352
Revises: e6b3d9a2c418
Create Date: 2026-12-08 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c9a1e4f7b352"
down_revision: str | Sequence[str] | None = "e6b3d9a2c418"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

SECURE_SEARCH_PATH = "pg_catalog, public, pg_temp"

CREATE_ORGANIZATIONS_NAMED = f"""CREATE OR REPLACE FUNCTION organizations_named(p_name text)
    RETURNS SETOF text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = {SECURE_SEARCH_PATH}
AS $$SELECT id FROM organizations WHERE lower(btrim(name)) = lower(btrim(p_name)) ORDER BY id$$"""

DROP_ORGANIZATIONS_NAMED = "DROP FUNCTION IF EXISTS organizations_named(text)"


def upgrade() -> None:
    op.execute(CREATE_ORGANIZATIONS_NAMED)


def downgrade() -> None:
    op.execute(DROP_ORGANIZATIONS_NAMED)

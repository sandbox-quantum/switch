"""workspace services on by default

`tenants.services_on_by_default` says whether a catalog service no workspace
admin has switched on or off (`workspace_service_settings`) is on in the
workspace. A workspace made from now on starts with every service on, the
column's new default, and every existing workspace is set on too: nothing
ever wrote the column but `f68b679599ab`, so none of them chose off.

A service a workspace admin switched off keeps its row and stays off, and an
organization's setting still comes first where it has one.

Expand only: a release from before this revision reads the column as it is,
and one that creates a workspace without naming it gets the new default.

Revision ID: c35549201790
Revises: b8d3f1a6c2e4
Create Date: 2026-12-04 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c35549201790"
down_revision: str | Sequence[str] | None = "b8d3f1a6c2e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.alter_column("tenants", "services_on_by_default", server_default="true")
    op.execute(
        "UPDATE tenants SET services_on_by_default = true "
        "WHERE services_on_by_default = false"
    )


def downgrade() -> None:
    op.alter_column("tenants", "services_on_by_default", server_default="false")

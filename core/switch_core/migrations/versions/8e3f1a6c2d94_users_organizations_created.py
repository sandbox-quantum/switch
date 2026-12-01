"""users.organizations_created: the count the one-organization rule reads

Revision ID: 8e3f1a6c2d94
Revises: 5c50c7ae76dd

Each person may create one organization (`GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE`).
Nothing recorded who created an organization except its audit log, which is
scoped to the organization, so a person's creations are counted on their row
as `workspaces_created` counts workspaces.

Existing people start from the organizations their audit logs name them as
creating. An organization with no such record, made by `238c68b7306e` for a
workspace that predates organizations, counts for each of its `org_admin`s,
who own it.

Expand only: a column with a default, which an older release never reads and
fills when it inserts a user.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8e3f1a6c2d94"
down_revision: str | Sequence[str] | None = "5c50c7ae76dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "organizations_created",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.execute(
        """
        UPDATE users
        SET organizations_created = created.n
        FROM (
            SELECT user_id, count(*) AS n
            FROM (
                SELECT actor_user_id AS user_id, organization_id
                FROM organization_audit_events
                WHERE action = 'organization.created'
                  AND actor_user_id IS NOT NULL
                UNION
                SELECT m.user_id, m.organization_id
                FROM organization_members AS m
                WHERE m.role = 'org_admin'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM organization_audit_events AS e
                      WHERE e.organization_id = m.organization_id
                        AND e.action = 'organization.created'
                  )
            ) AS made
            GROUP BY user_id
        ) AS created
        WHERE users.id = created.user_id
        """
    )


def downgrade() -> None:
    op.drop_column("users", "organizations_created")

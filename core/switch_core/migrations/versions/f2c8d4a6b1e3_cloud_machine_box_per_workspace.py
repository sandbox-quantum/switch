"""cloud_machines.tenant_id: a box serves one workspace, one box per person per workspace

A person now has a box in each workspace they use Switch Cloud in, rather
than one box for all of them. A v1 machine is still the person's one machine,
whatever workspaces it serves.

Each existing box takes the workspace it serves: the first of its
`machine_workspaces` rows (oldest, then by id, as `tenants_of_cloud_machine`
orders them). Since the one-workspace rule a box serves exactly one; an
older box that served two keeps the first, and the other workspace gets a
box of its own on first use. A box with no workspace row (a pool box, or one
set aside) stays null.

The one-live-machine-per-person index becomes two: one live v1 machine per
person, and one live box per person per workspace.

Not expand-only: it replaces a unique index.

Revision ID: f2c8d4a6b1e3
Revises: a1d7c3e9f402
Create Date: 2026-12-01

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2c8d4a6b1e3"
down_revision: str | Sequence[str] | None = "a1d7c3e9f402"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("cloud_machines", sa.Column("tenant_id", sa.Text(), nullable=True))
    op.execute(
        """
        UPDATE cloud_machines AS m
        SET tenant_id = (
            SELECT w.tenant_id FROM machine_workspaces AS w
            WHERE w.machine_id = m.id
            ORDER BY w.created_at, w.tenant_id
            LIMIT 1
        )
        WHERE m.backend = 'box'
        """
    )
    op.create_index("ix_cloud_machines_tenant_id", "cloud_machines", ["tenant_id"])
    op.drop_index("uq_cloud_machine_owner", table_name="cloud_machines")
    op.create_index(
        "uq_cloud_machine_owner_vm",
        "cloud_machines",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("state <> 'deleted' AND backend = 'vm'"),
    )
    op.create_index(
        "uq_cloud_machine_owner_box",
        "cloud_machines",
        ["tenant_id", "owner_id"],
        unique=True,
        postgresql_where=sa.text("state <> 'deleted' AND backend = 'box'"),
    )


def downgrade() -> None:
    op.drop_index("uq_cloud_machine_owner_box", table_name="cloud_machines")
    op.drop_index("uq_cloud_machine_owner_vm", table_name="cloud_machines")
    op.create_index(
        "uq_cloud_machine_owner",
        "cloud_machines",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("state <> 'deleted'"),
    )
    op.drop_index("ix_cloud_machines_tenant_id", table_name="cloud_machines")
    op.drop_column("cloud_machines", "tenant_id")

"""retire agent keys: agents run through agent controllers only

An agent used to have an API key of its own (`api_keys` type `agent`), and
people added agents with a registration key (`registration`), the
deployment-wide `AGENT_REGISTRATION_TOKEN` (`bootstrap`), or a key retired
from either (`retired`). Agents now run only on agent controllers, which act
for them with credentials of their own (`controller`, `controller_enrollment`),
and nothing reads any of those other keys. This deletes them, and empties
`agents.api_key_id`, the column that named an agent's key, dropping its index
and its foreign key: a row the release before this one writes during the
deploy must not keep a key from being deleted with its holder.

An agent that ran with its own key and is not placed on a controller stays
registered, with its rooms, but nothing runs it until its owner places it on
one. How many there are is logged per workspace.

The column itself stays, nullable and empty, so the release before this one
can still read `agents` while it serves beside this one during a rolling
deploy; the next release drops it. Not `expand_only` all the same: the keys
the release before this one authenticates agents and registrations with are
deleted, so a pod of it that restarts is refused, as on any revision that is
not `expand_only`, and its agents' keys stop working the moment this commits.

Dropping the foreign key takes an ACCESS EXCLUSIVE lock on `api_keys` and
`agents` until the upgrade commits, bounded by `DB_MIGRATION_LOCK_TIMEOUT`.

The downgrade puts the index and the foreign key back. The keys are not
restored, and the column stays nullable, since every row of it is empty.

Revision ID: a00f9ddb7afb
Revises: f4b9c2e8a3d1
Create Date: 2026-12-03 00:00:00.000000

"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a00f9ddb7afb"
down_revision: str | Sequence[str] | None = "f4b9c2e8a3d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

RETIRED_KEY_TYPES = ("agent", "registration", "bootstrap", "retired")


def upgrade() -> None:
    bind = op.get_bind()
    unplaced = bind.execute(
        sa.text(
            """
            SELECT t.slug, count(*)
            FROM agents a
            JOIN tenants t ON t.id = a.tenant_id
            WHERE a.api_key_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM agent_definitions d
                  WHERE d.tenant_id = a.tenant_id
                    AND d.agent_id = a.id
                    AND d.controller_id IS NOT NULL
              )
            GROUP BY t.slug
            ORDER BY t.slug
            """
        )
    ).all()

    op.drop_constraint("fk_agents_api_key", "agents", type_="foreignkey")
    op.drop_index("ix_agents_api_key_id", table_name="agents")
    op.alter_column("agents", "api_key_id", existing_type=sa.Text(), nullable=True)
    op.execute("UPDATE agents SET api_key_id = NULL WHERE api_key_id IS NOT NULL")
    op.execute(
        sa.text("DELETE FROM api_keys WHERE type IN :types").bindparams(
            sa.bindparam("types", value=RETIRED_KEY_TYPES, expanding=True)
        )
    )

    for slug, count in unplaced:
        logger.warning(
            "Workspace %s has %d agent(s) that ran with their own key and are "
            "on no agent controller; they stay registered, and run again once "
            "placed on one. Takes effect when the upgrade commits.",
            slug,
            count,
        )


def downgrade() -> None:
    op.create_index("ix_agents_api_key_id", "agents", ["api_key_id"])
    op.create_foreign_key(
        "fk_agents_api_key",
        "agents",
        "api_keys",
        ["tenant_id", "api_key_id"],
        ["tenant_id", "id"],
    )

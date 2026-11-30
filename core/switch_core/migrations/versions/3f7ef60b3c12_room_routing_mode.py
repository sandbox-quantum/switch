"""one routing mode per room, and a workspace default

Each room's routing mode is its metadata key `routing`,
`{"mode": ..., "agent_id": ...}`, read through `decision/routing.py`; a room
without one follows its workspace's default, the new
`decision_settings.default_routing`, and a workspace without one follows the
server's (`DECISION_DEFAULT_ROUTING`).

Every room's older switches are mapped to the mode that behaves the same,
as `decision/routing.legacy_routing_in` reads them:

- `main_agent_id` set: `one_agent` with that agent;
- else `auto_route_on` true: `auto_route`;
- else `auto_route_on` false: `follow_ups`, or `mentions_only` where
  `follow_ups_off` is true;
- else no `routing`: the room follows the defaults.

The older keys are left in place, and a release with `routing` keeps writing
them to match it, so a release from before this revision reads each room as
it did. `switch_core.routing_migration_dryrun` prints what this does to each
room without changing anything.

`decision_settings.backend` becomes nullable: a workspace can set a default
routing mode without choosing a backend, which a NULL backend means (the
server default, as no row did). Not expand only for that reason: a release
from before this revision cannot read a row with no backend.

Downgrading removes `routing` from every room, which the older keys then
describe, deletes the rows that hold only a default routing mode and drops
the column.

Revision ID: 3f7ef60b3c12
Revises: 8e3f1a6c2d94
Create Date: 2026-11-30 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f7ef60b3c12"
down_revision: str | None = "8e3f1a6c2d94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = False

_CHECK = "ck_decision_settings_default_routing"

_ASSIGNED = (
    "jsonb_typeof(metadata->'main_agent_id') = 'string' "
    "AND metadata->>'main_agent_id' <> ''"
)

ROOM_ROUTING_UPDATE = f"""
UPDATE rooms
SET metadata = metadata || jsonb_build_object(
    'routing',
    CASE
        WHEN {_ASSIGNED} THEN jsonb_build_object(
            'mode', 'one_agent', 'agent_id', metadata->>'main_agent_id'
        )
        WHEN metadata->'auto_route_on' = 'true'::jsonb THEN jsonb_build_object(
            'mode', 'auto_route', 'agent_id', NULL
        )
        WHEN metadata->'follow_ups_off' = 'true'::jsonb THEN jsonb_build_object(
            'mode', 'mentions_only', 'agent_id', NULL
        )
        ELSE jsonb_build_object('mode', 'follow_ups', 'agent_id', NULL)
    END
)
WHERE metadata IS NOT NULL
  AND metadata->'routing' IS NULL
  AND (
      ({_ASSIGNED})
      OR metadata->'auto_route_on' IN ('true'::jsonb, 'false'::jsonb)
  )
"""


def upgrade() -> None:
    op.add_column(
        "decision_settings", sa.Column("default_routing", sa.Text(), nullable=True)
    )
    op.create_check_constraint(
        _CHECK,
        "decision_settings",
        "default_routing IN ('auto_route', 'follow_ups', 'mentions_only')",
    )
    op.alter_column("decision_settings", "backend", nullable=True)
    op.execute(ROOM_ROUTING_UPDATE)


def downgrade() -> None:
    op.execute(
        "UPDATE rooms SET metadata = metadata - 'routing' "
        "WHERE metadata->'routing' IS NOT NULL"
    )
    op.execute("DELETE FROM decision_settings WHERE backend IS NULL")
    op.alter_column("decision_settings", "backend", nullable=False)
    op.drop_constraint(_CHECK, "decision_settings", type_="check")
    op.drop_column("decision_settings", "default_routing")

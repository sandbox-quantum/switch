"""decision_settings.backend: the server default or the workspace's endpoint

Workspaces no longer choose the model behind auto-route: the operator does,
in the decision service's configuration. `decision_settings.backend` is now
NULL (the server's decision service, which a workspace with no row uses too;
the room routing migration `3f7ef60b3c12` made the column nullable for it) or
`endpoint` (the workspace's own, self-hosted servers only).

Rows are rewritten before the CHECK is narrowed:

- a model choice (`haiku_anthropic`, `haiku_bedrock`, `self_hosted`,
  `gemini`) becomes NULL, keeping its threshold and dropping its key (the
  Anthropic key a workspace saved for `haiku_anthropic`);
- `none` (auto-route off in the workspace) becomes NULL, and the workspace's
  default routing becomes `follow_ups` where it has none of its own, so its
  rooms that never chose a mode still don't auto-route.

Not expand only: a release from before the room routing migration cannot read
a row with no backend, and can no longer save a model choice.

Downgrading only widens the CHECK again: a NULL backend is what the room
routing revision below this one reads as the server default. A workspace
that had `none` keeps its `follow_ups` default routing there.

Revision ID: 5f2c8e1a9d47
Revises: 7b4d2e9c1a30
Create Date: 2026-11-30 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "5f2c8e1a9d47"
down_revision: str | Sequence[str] | None = "7b4d2e9c1a30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = False

_TABLE = "decision_settings"
_CHECK = "ck_decision_settings_backend"
_OLD_CHECK = (
    "backend IN ('none', 'endpoint', 'haiku_anthropic', 'haiku_bedrock', "
    "'self_hosted', 'gemini')"
)
_NEW_CHECK = "backend = 'endpoint'"


def upgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.execute(
        f"UPDATE {_TABLE} SET backend = NULL, endpoint = NULL, "
        "api_key_encrypted = NULL "
        "WHERE backend IN ('haiku_anthropic', 'haiku_bedrock', 'self_hosted', "
        "'gemini')"
    )
    op.execute(
        f"UPDATE {_TABLE} SET default_routing = 'follow_ups' "
        "WHERE backend = 'none' AND default_routing IS NULL"
    )
    op.execute(
        f"UPDATE {_TABLE} SET backend = NULL, endpoint = NULL, "
        "api_key_encrypted = NULL WHERE backend = 'none'"
    )
    op.create_check_constraint(_CHECK, _TABLE, _NEW_CHECK)


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.create_check_constraint(_CHECK, _TABLE, _OLD_CHECK)

"""decision_settings.backend: the server default or the workspace's endpoint

Workspaces no longer choose the model behind auto-route: the operator does,
in the decision service's configuration. `decision_settings.backend` now
holds `server_default` (the server's decision service, which a workspace
with no row uses too) or `endpoint` (the workspace's own, self-hosted
servers only), and defaults to `server_default`, so a row written for another
of the workspace's settings uses the server's service.

Rows are rewritten before the CHECK is narrowed:

- a model choice (`haiku_anthropic`, `haiku_bedrock`, `self_hosted`,
  `gemini`) becomes `server_default`, keeping its threshold and dropping its
  key (the Anthropic key a workspace saved for `haiku_anthropic`);
- `none` (auto-route off in the workspace) becomes `server_default`, and the
  workspace's default routing becomes `follow_ups` where it has none of its
  own, so its rooms that never chose a mode still don't auto-route.

The second needs `decision_settings.default_routing`, which the room routing
migration adds: this revision must come after it in the chain. Should it run
without that column while `none` rows exist, it stops rather than turn
auto-route on in those workspaces.

Not expand only: a release from before this revision reads `server_default`
as a value it does not know (auto-route off in that workspace, with a
warning) and can no longer save a model choice.

Downgrading deletes the `server_default` rows (the old schema's "no row"),
their threshold with them, and widens the CHECK again.

Revision ID: 5f2c8e1a9d47
Revises: 7b4d2e9c1a30
Create Date: 2026-11-30 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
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
_NEW_CHECK = "backend IN ('server_default', 'endpoint')"


def _has_default_routing() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns(_TABLE)
    return any(column["name"] == "default_routing" for column in columns)


def upgrade() -> None:
    bind = op.get_bind()
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.execute(
        f"UPDATE {_TABLE} SET backend = 'server_default', endpoint = NULL, "
        "api_key_encrypted = NULL "
        "WHERE backend IN ('haiku_anthropic', 'haiku_bedrock', 'self_hosted', "
        "'gemini')"
    )
    off = bind.scalar(sa.text(f"SELECT count(*) FROM {_TABLE} WHERE backend = 'none'"))
    if off:
        if not _has_default_routing():
            raise RuntimeError(
                f"{off} workspace(s) turned auto-route off with decision backend "
                "'none', which becomes their default routing 'follow_ups', but "
                "decision_settings.default_routing does not exist yet: this "
                "revision must run after the migration that adds it."
            )
        op.execute(
            f"UPDATE {_TABLE} SET default_routing = 'follow_ups' "
            "WHERE backend = 'none' AND default_routing IS NULL"
        )
        op.execute(
            f"UPDATE {_TABLE} SET backend = 'server_default', endpoint = NULL, "
            "api_key_encrypted = NULL WHERE backend = 'none'"
        )
    op.create_check_constraint(_CHECK, _TABLE, _NEW_CHECK)
    op.alter_column(_TABLE, "backend", server_default=sa.text("'server_default'"))


def downgrade() -> None:
    op.alter_column(_TABLE, "backend", server_default=None)
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.execute(f"DELETE FROM {_TABLE} WHERE backend = 'server_default'")
    op.create_check_constraint(_CHECK, _TABLE, _OLD_CHECK)

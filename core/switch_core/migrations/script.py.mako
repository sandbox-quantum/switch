"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

# revision identifiers, used by Alembic.
revision: str = ${repr(up_revision)}
down_revision: Union[str, None] = ${repr(down_revision)}
branch_labels: Union[str, Sequence[str], None] = ${repr(branch_labels)}
depends_on: Union[str, Sequence[str], None] = ${repr(depends_on)}
# True only when a switch-core release from before this revision can go on
# serving on the schema it leaves: it adds tables, nullable or defaulted
# columns, or indexes, and drops, renames or tightens nothing an older release
# reads or writes. During a rolling deploy both releases serve at once, and an
# older one restarted after this ran accepts it only if this is True
# (`db/schema_version.py`). A contracting change ships as its own revision, a
# release after the code stopped using what it removes.
expand_only: bool = False
# An index on a table that grows with use rather than with configuration
# (`messages`, `agent_events`, `session_activity_items`, the audit events) is
# built with `create_index_concurrently` and dropped with
# `drop_index_concurrently` (`switch_core.db.concurrent_index`), never with
# `op.create_index`: the upgrade runs in one transaction, and a plain build
# there blocks every write to the table until it commits, for as long as the
# build takes, while the older release is still serving. A concurrent build
# commits what the upgrade did before it, so give it a revision of its own.


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}

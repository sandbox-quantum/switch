"""deployment_identity.pseudonym_key: the key telemetry pseudonyms are made with

Revision ID: b6d2e9f4a1c7
Revises: 5f2c8e1a9d47

Product telemetry reports the person behind an event under an id derived from
their account with this key (`telemetry/pseudonyms.py`), so Amplitude can count
people without ever receiving an account id. The database makes the key, for
the existing row and for one seeded later, from `gen_random_uuid()`, a strong
random source.

Expand only: a column with a default, which an older release never reads.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6d2e9f4a1c7"
down_revision: str | Sequence[str] | None = "5f2c8e1a9d47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

_RANDOM_32_BYTES = "decode(replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', ''), 'hex')"


def upgrade() -> None:
    op.add_column(
        "deployment_identity",
        sa.Column(
            "pseudonym_key",
            sa.LargeBinary(),
            server_default=sa.text(_RANDOM_32_BYTES),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("deployment_identity", "pseudonym_key")

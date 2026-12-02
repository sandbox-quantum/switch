"""claim agent_first_reply for every agent that already exists

Revision ID: c8d9e0f1a2b3
Revises: a6d3f1c8e925

`agent_first_reply` reports an agent's time from creation to its first post,
once per agent, guarded by a claim in `telemetry_milestones`. An agent that
already exists at this migration has either already replied unobserved or was
created before this metric existed; without a claim, its next post after
deploy would report its whole age (weeks or months) as time-to-first-reply
and skew onboarding metrics.

This migration claims `agent_first_reply:<id>` for every existing agent so
only agents created after deploy report `agent_first_reply`.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c8d9e0f1a2b3"
down_revision: str | Sequence[str] | None = "a6d3f1c8e925"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Runs as the schema owner, which row-level security does not restrict, so
    # every tenant's agents are seen.
    op.execute(
        """
        INSERT INTO telemetry_milestones (name)
        SELECT 'agent_first_reply:' || id FROM agents
        ON CONFLICT (name) DO NOTHING
        """
    )


def downgrade() -> None:
    # The claims taken here cannot be told apart from ones a real report took,
    # and keeping them only keeps those existing agents quiet.
    pass

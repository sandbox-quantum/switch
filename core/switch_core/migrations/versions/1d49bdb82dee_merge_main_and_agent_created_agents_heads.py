"""Merge main's migration head with the agent-created-agents head.

a3c9e5d1b7f2 stays on the parent it was written on, since a server that ran
the agent-created-sitcoms branch already has it; this merge lets such a server
apply the migrations main added since, and a fresh one apply both lines.
"""

revision = "1d49bdb82dee"
down_revision = ("182e110d454d", "a3c9e5d1b7f2")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

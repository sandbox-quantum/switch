"""Merge skills sharing with service grants' destructive mode.

Both branched from `d5f1c3a8e204`: skills sharing (`eae2e4bde917`, then the
admin controls `b7c3e9d14a62`) and main's `d9e4f1a2b3c4`. Neither touches the
other's tables.
"""

revision = "f2a7c4e9b815"
down_revision = ("b7c3e9d14a62", "d9e4f1a2b3c4")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

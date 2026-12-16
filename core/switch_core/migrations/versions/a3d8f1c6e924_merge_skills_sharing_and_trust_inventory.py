"""Merge skills sharing with the trust agent inventory.

Main's `8c41e7a2d5f3` came after `d9e4f1a2b3c4`, which skills sharing's merge
`f2a7c4e9b815` had already joined. Neither touches the other's tables.
"""

revision = "a3d8f1c6e924"
down_revision = ("f2a7c4e9b815", "8c41e7a2d5f3")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

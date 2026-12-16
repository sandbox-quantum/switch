"""Merge optional S3 skill storage with skills sharing / trust inventory merge.

S3 skill storage (`a4d8e2f19c3b`) branched from `f2a7c4e9b815`; skills sharing
later merged main's trust agent inventory (`8c41e7a2d5f3`) at `a3d8f1c6e924`.
Neither touches the other's tables.
"""

revision = "c7e9b2d4a108"
down_revision = ("a3d8f1c6e924", "a4d8e2f19c3b")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

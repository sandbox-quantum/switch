"""Share skills across the workspace: visibility and kept copies on `user_skills`.

Marked `expand_only`: every column is nullable or has a server default, so a
pod that does not know them keeps inserting and updating skills as before.

`read_visibility` is `private` or `public`, the values documents use. The
`kept_*` columns mark a kept copy: the private row a person gets when the
owner of a shared skill their agents use stops sharing it, deletes it or
leaves the workspace. `kept_from_skill_id` has no foreign key because the
skill it names may be deleted. `kept_from_owner_id` is cleared by the database
when that account is deleted, so no name outlives the person. A kept copy is
always private (`ck_user_skills_kept_private`): it is someone else's content,
held for the agents that already had it, and is never shared again.
"""

import sqlalchemy as sa
from alembic import op

revision = "eae2e4bde917"
down_revision = "8c41e7a2d5f3"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "user_skills",
        sa.Column(
            "read_visibility",
            sa.Text(),
            nullable=False,
            server_default="private",
        ),
    )
    op.add_column(
        "user_skills", sa.Column("kept_from_skill_id", sa.Text(), nullable=True)
    )
    op.add_column(
        "user_skills", sa.Column("kept_from_owner_id", sa.Text(), nullable=True)
    )
    op.add_column(
        "user_skills",
        sa.Column("kept_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("user_skills", sa.Column("kept_reason", sa.Text(), nullable=True))
    op.create_foreign_key(
        "fk_user_skills_kept_from_owner",
        "user_skills",
        "users",
        ["kept_from_owner_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "ck_user_skills_read_visibility",
        "user_skills",
        "read_visibility IN ('private', 'public')",
    )
    op.create_check_constraint(
        "ck_user_skills_kept_reason",
        "user_skills",
        "kept_reason IS NULL OR kept_reason IN ('unshared', 'deleted', 'owner_left')",
    )
    op.create_check_constraint(
        "ck_user_skills_kept_private",
        "user_skills",
        "kept_from_skill_id IS NULL OR read_visibility = 'private'",
    )
    op.create_index(
        "ix_user_skills_tenant_read_visibility",
        "user_skills",
        ["tenant_id", "read_visibility"],
    )


def downgrade() -> None:
    op.drop_index("ix_user_skills_tenant_read_visibility", table_name="user_skills")
    op.drop_constraint("ck_user_skills_kept_private", "user_skills", type_="check")
    op.drop_constraint("ck_user_skills_kept_reason", "user_skills", type_="check")
    op.drop_constraint("ck_user_skills_read_visibility", "user_skills", type_="check")
    op.drop_constraint(
        "fk_user_skills_kept_from_owner", "user_skills", type_="foreignkey"
    )
    op.drop_column("user_skills", "kept_reason")
    op.drop_column("user_skills", "kept_at")
    op.drop_column("user_skills", "kept_from_owner_id")
    op.drop_column("user_skills", "kept_from_skill_id")
    op.drop_column("user_skills", "read_visibility")

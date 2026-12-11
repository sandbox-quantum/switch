"""Add expand-only Skills phase 2 PR 1 columns (`user_skills` source/trust/import hash, `tenants` & `organizations` GitHub import switches).

Marked `expand_only`: adds nullable columns to `user_skills` and boolean columns
with SQL `server_default=true` to `tenants` and `organizations`, so older pods
continue to insert rows. Because an older image refuses to start when the
deployment lists a feature flag it does not know, remove `skills_github_import`
from the deployment config before reverting the image.
"""

import sqlalchemy as sa
from alembic import op

revision = "e7f4a2c91b03"
down_revision = "9d4e7f12b801"
branch_labels = None
depends_on = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column("user_skills", sa.Column("source_url", sa.Text(), nullable=True))
    op.add_column("user_skills", sa.Column("source_kind", sa.Text(), nullable=True))
    op.add_column(
        "user_skills",
        sa.Column("imported_content_sha256", sa.Text(), nullable=True),
    )
    op.add_column("user_skills", sa.Column("trust_status", sa.Text(), nullable=True))
    op.add_column("user_skills", sa.Column("trust_note", sa.Text(), nullable=True))

    op.add_column(
        "tenants",
        sa.Column(
            "skills_github_import_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "organizations",
        sa.Column(
            "skills_github_import_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.drop_column("organizations", "skills_github_import_enabled")
    op.drop_column("tenants", "skills_github_import_enabled")
    op.drop_column("user_skills", "trust_note")
    op.drop_column("user_skills", "trust_status")
    op.drop_column("user_skills", "imported_content_sha256")
    op.drop_column("user_skills", "source_kind")
    op.drop_column("user_skills", "source_url")

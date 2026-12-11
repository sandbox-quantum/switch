"""invitations: links that join an organization kept in a directory

A shareable link can now be made for an organization whose members its
directory (WorkOS) keeps: `organization_link` marks one, which redeeming adds
the person to the directory's organization as a Member, and
`allowed_domains`, when set, names the email domains it is good for. Such a
link is always a link (no address) for a Member, which the check holds.

Expand only: two columns, one defaulting to false and one nullable, and a
check every existing row passes. A release from before this revision writes
neither, so its rows are plain workspace links, which a linked organization
still refuses.

Revision ID: a7d3e91c4b62
Revises: 182e110d454d
Create Date: 2026-12-07 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "a7d3e91c4b62"
down_revision: str | Sequence[str] | None = "182e110d454d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "invitations",
        sa.Column(
            "organization_link",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "invitations",
        sa.Column("allowed_domains", ARRAY(sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_invitations_organization_link_is_member_link",
        "invitations",
        "NOT organization_link OR (email IS NULL AND role = 'member')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_invitations_organization_link_is_member_link", "invitations")
    op.drop_column("invitations", "allowed_domains")
    op.drop_column("invitations", "organization_link")

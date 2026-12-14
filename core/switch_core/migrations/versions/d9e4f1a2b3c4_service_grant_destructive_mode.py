"""Add destructive_mode and allowed_destructive_tools to service_grants.

Revision ID: d9e4f1a2b3c4
Revises: 82b2eb7cd84f
Create Date: 2026-12-10 21:45:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d9e4f1a2b3c4"
down_revision: str | Sequence[str] | None = "82b2eb7cd84f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "service_grants",
        sa.Column(
            "destructive_mode",
            sa.Text(),
            nullable=False,
            server_default="off",
        ),
    )
    op.add_column(
        "service_grants",
        sa.Column(
            "allowed_destructive_tools",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "ck_service_grants_destructive_mode",
        "service_grants",
        "destructive_mode IN ('off', 'ask', 'allow')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_service_grants_destructive_mode",
        "service_grants",
        type_="check",
    )
    op.drop_column("service_grants", "allowed_destructive_tools")
    op.drop_column("service_grants", "destructive_mode")

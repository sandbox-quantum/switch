"""room user skills: Library skills attached to a room

A new table, `room_user_skills`, holding which Library skills are attached to
which room, who attached each and when. Every agent in the room whose owner
may use a skill gets it in its session there.

Expand only: a new, empty table. A release from before this revision never
reads it, and the legacy `room_skills` table is left as it is.

Revision ID: c4a7e2d9b815
Revises: 3b7e1c9a5d24
Create Date: 2026-12-21 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4a7e2d9b815"
down_revision: str | None = "3b7e1c9a5d24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.create_table(
        "room_user_skills",
        sa.Column(
            "tenant_id",
            sa.Text(),
            sa.ForeignKey("tenants.id", name="fk_room_user_skills_tenant"),
            nullable=False,
        ),
        sa.Column("room_id", sa.Text(), primary_key=True),
        sa.Column("skill_id", sa.Text(), primary_key=True),
        sa.Column(
            "attached_by",
            sa.Text(),
            sa.ForeignKey(
                "users.id", name="fk_room_user_skills_attached_by", ondelete="SET NULL"
            ),
            nullable=True,
        ),
        sa.Column(
            "attached_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "room_id"],
            ["rooms.tenant_id", "rooms.id"],
            name="fk_room_user_skills_room",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "skill_id"],
            ["user_skills.tenant_id", "user_skills.id"],
            name="fk_room_user_skills_skill",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_room_user_skills_tenant_id", "room_user_skills", ["tenant_id"])
    op.create_index("ix_room_user_skills_skill_id", "room_user_skills", ["skill_id"])
    op.execute("ALTER TABLE room_user_skills ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON room_user_skills FOR ALL "
        "USING (tenant_id = (SELECT require_tenant_id())) "
        "WITH CHECK (tenant_id = (SELECT require_tenant_id()))"
    )


def downgrade() -> None:
    op.drop_table("room_user_skills")

"""box_update_requests: a cloud device updated now, at its owner's press

One row per press of Update in Settings › Devices, and where it has got to:
waiting for the box's turns to end, putting it to sleep, the operator moving
it to the rollout's target, waking it and seeing it start. At most one per
machine is under way. Global, as `cloud_machines` is, and gone with its
machine.

Expand only: a new table, which an older release never reads.

Revision ID: b8d4f2a6c913
Revises: b7c3e9d14a62
Create Date: 2026-12-15 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8d4f2a6c913"
down_revision: str | Sequence[str] | None = "b7c3e9d14a62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

ACTIVE = "state IN ('waiting', 'still_busy', 'restarting', 'starting', 'ready_on_wake')"


def upgrade() -> None:
    op.create_table(
        "box_update_requests",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "machine_id",
            sa.Text(),
            sa.ForeignKey("cloud_machines.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "requested_by",
            sa.Text(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("may_interrupt", sa.Boolean(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text(), nullable=False, server_default="forward"),
        sa.Column("target_image", sa.Text(), nullable=False),
        sa.Column("previous_image", sa.Text(), nullable=True),
        sa.Column("was_asleep", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("downgraded", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("forced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("alert_due", sa.Text(), nullable=True),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("wake_held_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("wait_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stopping_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("woken_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("action_id", sa.Text(), nullable=True),
        sa.Column("action_claim", sa.Text(), nullable=True),
        sa.Column("action_lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("action_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("action_result", sa.Text(), nullable=True),
        sa.Column("action_failed_at", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "mode IN ('when_idle', 'now')", name="ck_box_update_request_mode"
        ),
        sa.CheckConstraint(
            "state IN ('waiting', 'still_busy', 'restarting', 'starting', "
            "'ready_on_wake', "
            "'done', 'failed')",
            name="ck_box_update_request_state",
        ),
        sa.CheckConstraint(
            "phase IN ('forward', 'back')", name="ck_box_update_request_phase"
        ),
        sa.CheckConstraint(
            "action_result IS NULL OR action_result IN ('done', 'failed')",
            name="ck_box_update_request_action_result",
        ),
    )
    op.create_index(
        "uq_box_update_request_active",
        "box_update_requests",
        ["machine_id"],
        unique=True,
        postgresql_where=sa.text(ACTIVE),
    )
    op.create_index(
        "ix_box_update_requests_machine_person",
        "box_update_requests",
        ["machine_id", "requested_by", "started_at"],
    )
    op.create_index("ix_box_update_requests_state", "box_update_requests", ["state"])


def downgrade() -> None:
    op.drop_index("ix_box_update_requests_state", table_name="box_update_requests")
    op.drop_index(
        "ix_box_update_requests_machine_person", table_name="box_update_requests"
    )
    op.drop_index("uq_box_update_request_active", table_name="box_update_requests")
    op.drop_table("box_update_requests")

"""What Core did about a box's pending image update (`box_update_records`):
when its owner was told and when the box was stopped for it.

The update sweep (`visibility.box_updates`) calls these with a session bound
to no workspace, as it reads every box at once: the table is global, as the
machine row it belongs to. Nothing here commits; the caller does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import BoxUpdateRecord as BoxUpdateRow

SEVERITIES = frozenset({"critical", "high", "medium", "low"})


@dataclass(frozen=True)
class BoxUpdateRecord:
    severity: str
    notified_at: datetime
    stop_at: datetime
    stopped_at: datetime | None


async def update_record(
    session: AsyncSession, machine_id: str, image: str
) -> BoxUpdateRecord | None:
    """What was done about `machine_id`'s update to `image`, or None if nothing."""
    row = await session.scalar(
        select(BoxUpdateRow).where(
            BoxUpdateRow.machine_id == machine_id, BoxUpdateRow.image == image
        )
    )
    if row is None:
        return None
    return BoxUpdateRecord(
        severity=row.severity,
        notified_at=row.notified_at,
        stop_at=row.stop_at,
        stopped_at=row.stopped_at,
    )


async def record_notified(
    session: AsyncSession,
    machine_id: str,
    image: str,
    severity: str,
    stop_at: datetime,
    now: datetime,
) -> bool:
    """Record that the owner was told of `machine_id`'s update to `image`, to
    be stopped at `stop_at`. False when it was already recorded (another Core
    process, or an earlier pass), so the owner is told once."""
    if severity not in SEVERITIES:
        raise ValueError("not an update severity")
    inserted = await session.scalar(
        insert(BoxUpdateRow)
        .values(
            machine_id=machine_id,
            image=image,
            severity=severity,
            notified_at=now,
            stop_at=stop_at,
        )
        .on_conflict_do_nothing(index_elements=["machine_id", "image"])
        .returning(BoxUpdateRow.machine_id)
    )
    return inserted is not None


async def record_stopped(
    session: AsyncSession, machine_id: str, image: str, now: datetime
) -> None:
    """Record that `machine_id` was stopped for its update to `image`: the
    first stop stands. Nothing when the owner was never recorded as told."""
    await session.execute(
        update(BoxUpdateRow)
        .where(
            BoxUpdateRow.machine_id == machine_id,
            BoxUpdateRow.image == image,
            BoxUpdateRow.stopped_at.is_(None),
        )
        .values(stopped_at=now)
        .execution_options(synchronize_session=False)
    )

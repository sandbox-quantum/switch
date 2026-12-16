"""What Core did about a box's pending image update (`box_update_records`):
when its owner was told, when the box was stopped for it, and when it was
woken again on the new image.

The update sweep (`visibility.box_updates`) calls these with a session bound
to no workspace, as it reads every box at once: the table is global, as the
machine row it belongs to. Nothing here commits; the caller does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import BoxUpdateRecord as BoxUpdateRow

SEVERITIES = frozenset({"critical", "high", "low"})


@dataclass(frozen=True)
class BoxUpdateRecord:
    severity: str
    notified_at: datetime | None
    stop_at: datetime | None
    stopped_at: datetime | None
    woken_at: datetime | None
    movable_at: datetime | None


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
        woken_at=row.woken_at,
        movable_at=row.movable_at,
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
    process, or an earlier pass), so the owner is told once. A row a quiet
    stop left, with no notice on it yet, takes the notice."""
    if severity not in SEVERITIES:
        raise ValueError("not an update severity")
    statement = insert(BoxUpdateRow).values(
        machine_id=machine_id,
        image=image,
        severity=severity,
        notified_at=now,
        stop_at=stop_at,
    )
    inserted = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=["machine_id", "image"],
            set_={
                "severity": statement.excluded.severity,
                "notified_at": statement.excluded.notified_at,
                "stop_at": statement.excluded.stop_at,
            },
            where=BoxUpdateRow.notified_at.is_(None),
        ).returning(BoxUpdateRow.machine_id)
    )
    return inserted is not None


async def record_movable(
    session: AsyncSession, machine_id: str, image: str, severity: str, now: datetime
) -> datetime:
    """Record when `machine_id` was first seen movable for its update to
    `image` (kept from then on, so it's stable across passes and Core
    processes), and return it."""
    if severity not in SEVERITIES:
        raise ValueError("not an update severity")
    statement = insert(BoxUpdateRow).values(
        machine_id=machine_id, image=image, severity=severity, movable_at=now
    )
    movable_at = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=["machine_id", "image"],
            set_={"movable_at": func.coalesce(BoxUpdateRow.movable_at, now)},
        ).returning(BoxUpdateRow.movable_at)
    )
    if movable_at is None:
        raise RuntimeError("the box update record wasn't written")
    return movable_at


async def restart_deadlines(session: AsyncSession, image: str) -> None:
    """While the rollout to `image` is held: forget each box's turn and the
    notice it was given, so its deadline counts from its turn again once the
    rollout goes on and its owner is told again before it. The stops and
    wakes on the rows stay."""
    await session.execute(
        update(BoxUpdateRow)
        .where(
            BoxUpdateRow.image == image,
            (BoxUpdateRow.movable_at.is_not(None))
            | (BoxUpdateRow.notified_at.is_not(None)),
        )
        .values(movable_at=None, notified_at=None, stop_at=None)
        .execution_options(synchronize_session=False)
    )


async def record_stopped(
    session: AsyncSession, machine_id: str, image: str, severity: str, now: datetime
) -> None:
    """Record that `machine_id` was stopped for its update to `image`, so it
    is woken once it runs that image: the latest stop, its wake still owed."""
    if severity not in SEVERITIES:
        raise ValueError("not an update severity")
    statement = insert(BoxUpdateRow).values(
        machine_id=machine_id, image=image, severity=severity, stopped_at=now
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["machine_id", "image"],
            set_={"stopped_at": now, "woken_at": None},
        )
    )


async def owed_wakes(session: AsyncSession, image: str) -> list[str]:
    """The boxes stopped for their update to `image` and not woken since."""
    return list(
        await session.scalars(
            select(BoxUpdateRow.machine_id).where(
                BoxUpdateRow.image == image,
                BoxUpdateRow.stopped_at.is_not(None),
                BoxUpdateRow.woken_at.is_(None),
            )
        )
    )


async def owed_wakes_elsewhere(
    session: AsyncSession, image: str
) -> list[tuple[str, str]]:
    """The boxes stopped for an update to an image other than `image` (one
    a newer target replaced) and not woken since, each with the image it was
    stopped for."""
    rows = await session.execute(
        select(BoxUpdateRow.machine_id, BoxUpdateRow.image).where(
            BoxUpdateRow.image != image,
            BoxUpdateRow.stopped_at.is_not(None),
            BoxUpdateRow.woken_at.is_(None),
        )
    )
    return [(machine_id, stopped_for) for machine_id, stopped_for in rows.all()]


async def owed_images(session: AsyncSession, machine_id: str) -> list[str]:
    """The images `machine_id` was stopped for and not woken since: the wakes
    still owed it, read fresh before a wake."""
    return list(
        await session.scalars(
            select(BoxUpdateRow.image).where(
                BoxUpdateRow.machine_id == machine_id,
                BoxUpdateRow.stopped_at.is_not(None),
                BoxUpdateRow.woken_at.is_(None),
            )
        )
    )


async def record_woken_everywhere(
    session: AsyncSession, machine_id: str, now: datetime
) -> None:
    """Record that `machine_id` was woken, or found awake already: no wake is
    owed it for any update it was stopped for."""
    await session.execute(
        update(BoxUpdateRow)
        .where(
            BoxUpdateRow.machine_id == machine_id,
            BoxUpdateRow.stopped_at.is_not(None),
            BoxUpdateRow.woken_at.is_(None),
        )
        .values(woken_at=now)
        .execution_options(synchronize_session=False)
    )


async def record_woken(
    session: AsyncSession, machine_id: str, image: str, now: datetime
) -> None:
    """Record that `machine_id`, stopped for its update to `image`, was woken
    on it, or found awake already: its wake is no longer owed."""
    await session.execute(
        update(BoxUpdateRow)
        .where(
            BoxUpdateRow.machine_id == machine_id,
            BoxUpdateRow.image == image,
            BoxUpdateRow.woken_at.is_(None),
        )
        .values(woken_at=now)
        .execution_options(synchronize_session=False)
    )

"""What Core did about a box's pending image update (`box_update_records`):
when its owner was told, when the box was stopped for it, and when it was
woken again on the new image.

The update sweep (`visibility.box_updates`) calls these with a session bound
to no workspace, as it reads every box at once: the table is global, as the
machine row it belongs to. Nothing here commits; the caller does.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.id_lists import any_of
from switch_core.db.models import BoxUpdateRecord as BoxUpdateRow
from switch_core.db.models import BoxUpdateTarget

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
    session: AsyncSession,
    machine_id: str,
    image: str,
    *,
    generation: int = 0,
    stale_before: datetime | None = None,
) -> BoxUpdateRecord | None:
    """What was done about `machine_id`'s update to `image`, or None if
    nothing, as it counts now: a turn and a notice from an earlier
    `generation` of the rollout (it has been held and resumed since) don't
    count, nor a notice from before `stale_before`."""
    row = await session.scalar(
        select(BoxUpdateRow).where(
            BoxUpdateRow.machine_id == machine_id, BoxUpdateRow.image == image
        )
    )
    return None if row is None else _record(row, generation, stale_before)


def _record(
    row: BoxUpdateRow, generation: int, stale_before: datetime | None
) -> BoxUpdateRecord:
    """A row as it counts now (`update_record`)."""
    current = (row.generation or 0) == generation
    notified_at = row.notified_at if current else None
    if (
        notified_at is not None
        and stale_before is not None
        and notified_at < stale_before
    ):
        notified_at = None
    return BoxUpdateRecord(
        severity=row.severity,
        notified_at=notified_at,
        stop_at=row.stop_at if notified_at is not None else None,
        stopped_at=row.stopped_at,
        woken_at=row.woken_at,
        movable_at=row.movable_at if current else None,
    )


async def update_records(
    session: AsyncSession,
    machine_ids: Collection[str],
    image: str,
    *,
    generation: int = 0,
    stale_before: datetime | None = None,
) -> dict[str, BoxUpdateRecord]:
    """`update_record` for many machines in one statement, by machine id: a
    machine nothing was done about is left out."""
    rows = await session.scalars(
        select(BoxUpdateRow).where(
            any_of(BoxUpdateRow.machine_id, machine_ids), BoxUpdateRow.image == image
        )
    )
    return {row.machine_id: _record(row, generation, stale_before) for row in rows}


async def record_notified(
    session: AsyncSession,
    machine_id: str,
    image: str,
    severity: str,
    stop_at: datetime,
    now: datetime,
    *,
    generation: int = 0,
    stale_before: datetime | None = None,
) -> bool:
    """Record that the owner was told of `machine_id`'s update to `image`, to
    be stopped at `stop_at`, recorded before the notice goes out (so a notice
    that can't be delivered still lets the stop come). False when it was
    already recorded (another Core process, or an earlier pass), so the owner
    is told once per `generation` of the rollout. A row a quiet stop left
    with no notice yet, one from an earlier generation, or one whose notice
    is from before `stale_before`, takes the new notice."""
    if severity not in SEVERITIES:
        raise ValueError("not an update severity")
    statement = insert(BoxUpdateRow).values(
        machine_id=machine_id,
        image=image,
        severity=severity,
        notified_at=now,
        stop_at=stop_at,
        generation=generation,
    )
    # A row from an earlier generation takes the notice; one from a later
    # generation (written by a Core process ahead of this one) is never taken
    # back.
    earlier = func.coalesce(BoxUpdateRow.generation, 0) < generation
    takes = BoxUpdateRow.notified_at.is_(None) | earlier
    if stale_before is not None:
        takes = takes | (BoxUpdateRow.notified_at < stale_before)
    takes = takes & (func.coalesce(BoxUpdateRow.generation, 0) <= generation)
    inserted = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=["machine_id", "image"],
            set_={
                "severity": statement.excluded.severity,
                "notified_at": statement.excluded.notified_at,
                "stop_at": statement.excluded.stop_at,
                "generation": generation,
                "movable_at": case((earlier, None), else_=BoxUpdateRow.movable_at),
            },
            where=takes,
        ).returning(BoxUpdateRow.machine_id)
    )
    return inserted is not None


async def record_movable(
    session: AsyncSession,
    machine_id: str,
    image: str,
    severity: str,
    now: datetime,
    *,
    generation: int = 0,
) -> datetime:
    """Record when `machine_id` was first seen movable for its update to
    `image` in this `generation` of the rollout (kept from then on, so it's
    stable across passes and Core processes), and return it. A turn or
    notice from an earlier generation is dropped."""
    if severity not in SEVERITIES:
        raise ValueError("not an update severity")
    statement = insert(BoxUpdateRow).values(
        machine_id=machine_id,
        image=image,
        severity=severity,
        movable_at=now,
        generation=generation,
    )
    earlier = func.coalesce(BoxUpdateRow.generation, 0) < generation
    movable_at = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=["machine_id", "image"],
            set_={
                "movable_at": case(
                    (earlier, now), else_=func.coalesce(BoxUpdateRow.movable_at, now)
                ),
                "notified_at": case((earlier, None), else_=BoxUpdateRow.notified_at),
                "stop_at": case((earlier, None), else_=BoxUpdateRow.stop_at),
                "generation": generation,
            },
            # Never back to an earlier generation (a Core process behind this
            # row's writer): its turn stands as written.
            where=func.coalesce(BoxUpdateRow.generation, 0) <= generation,
        ).returning(BoxUpdateRow.movable_at)
    )
    if movable_at is None:
        movable_at = await session.scalar(
            select(BoxUpdateRow.movable_at).where(
                BoxUpdateRow.machine_id == machine_id, BoxUpdateRow.image == image
            )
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


async def claim_email(
    session: AsyncSession, machine_id: str, image: str, now: datetime
) -> bool:
    """Claim the one email about `machine_id`'s update to `image`: True for
    the first caller (it sends it), False once anyone has, so the owner is
    emailed once per box and image whatever else happens."""
    claimed = await session.scalar(
        update(BoxUpdateRow)
        .where(
            BoxUpdateRow.machine_id == machine_id,
            BoxUpdateRow.image == image,
            BoxUpdateRow.emailed_at.is_(None),
        )
        .values(emailed_at=now)
        .returning(BoxUpdateRow.machine_id)
        .execution_options(synchronize_session=False)
    )
    return claimed is not None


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


#: The most update targets kept: older ones are dropped as new ones come.
MAX_TARGETS = 20


@dataclass(frozen=True)
class SeenTarget:
    digest: str  # `sha256:` and the first 12 hex characters
    image: str
    severity: str
    published_at: datetime


TargetSource = Literal["config", "operator", "seen"]


async def record_target(
    session: AsyncSession,
    *,
    image: str,
    severity: str,
    published_at: datetime,
    source: TargetSource,
    now: datetime,
) -> None:
    """Keep a target Core has seen, the first time it does (its order is
    when), with its urgency: the configuration's (`HOSTED_BOX_UPDATE`) wins,
    then the operator's own (`rollout.urgency`, with its health question),
    then low for one only seen. Only the latest `MAX_TARGETS` stay.

    The configuration naming an earlier target again (a rollback, say) puts
    it last, as the operator's own history does: the targets that came
    between are behind it, so a box on it isn't counted as missing them."""
    if severity not in SEVERITIES:
        raise ValueError("not an update severity")
    digest = image.rsplit("@", 1)[-1][: len("sha256:") + 12]
    statement = insert(BoxUpdateTarget).values(
        digest=digest,
        image=image,
        severity=severity,
        published_at=published_at,
        first_seen_at=now,
        named_by=source,
    )
    if source == "config":
        # Only the configuration moves a target last: it names one target at a
        # time, where the operator's may lag behind it for a while.
        newest = select(func.max(BoxUpdateTarget.first_seen_at)).scalar_subquery()
        again = BoxUpdateTarget.first_seen_at < newest
        statement = statement.on_conflict_do_update(
            index_elements=["digest"],
            set_={
                "image": statement.excluded.image,
                "severity": statement.excluded.severity,
                "published_at": statement.excluded.published_at,
                "named_by": source,
                "first_seen_at": case(
                    (again, statement.excluded.first_seen_at),
                    else_=BoxUpdateTarget.first_seen_at,
                ),
            },
            where=(BoxUpdateTarget.severity != statement.excluded.severity)
            | (BoxUpdateTarget.published_at != statement.excluded.published_at)
            | (BoxUpdateTarget.named_by != source)
            | again,
        )
    elif source == "operator":
        statement = statement.on_conflict_do_update(
            index_elements=["digest"],
            set_={"severity": statement.excluded.severity, "named_by": source},
            where=(BoxUpdateTarget.named_by != "config")
            & (
                (BoxUpdateTarget.severity != statement.excluded.severity)
                | (BoxUpdateTarget.named_by != source)
            ),
        )
    else:
        statement = statement.on_conflict_do_nothing(index_elements=["digest"])
    inserted = await session.execute(statement)
    if inserted.rowcount:  # type: ignore[attr-defined]
        kept = (
            select(BoxUpdateTarget.digest)
            .order_by(
                BoxUpdateTarget.first_seen_at.desc(), BoxUpdateTarget.digest.desc()
            )
            .limit(MAX_TARGETS)
        )
        await session.execute(
            delete(BoxUpdateTarget).where(BoxUpdateTarget.digest.not_in(kept))
        )


async def seen_targets(session: AsyncSession) -> list[SeenTarget]:
    """The targets Core has seen, oldest first."""
    rows = await session.scalars(
        select(BoxUpdateTarget).order_by(
            BoxUpdateTarget.first_seen_at, BoxUpdateTarget.digest
        )
    )
    return [
        SeenTarget(row.digest, row.image, row.severity, row.published_at)
        for row in rows
    ]

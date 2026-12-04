from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import RoomSchedule, require_tenant_id


class RoomScheduleStore:
    async def create(
        self, session: AsyncSession, schedule: RoomSchedule
    ) -> RoomSchedule:
        session.add(schedule)
        await session.flush()
        return schedule

    async def get(self, session: AsyncSession, schedule_id: str) -> RoomSchedule | None:
        result = await session.execute(
            select(RoomSchedule).where(
                RoomSchedule.id == schedule_id,
                RoomSchedule.tenant_id == require_tenant_id(),
            )
        )
        return result.scalar_one_or_none()

    async def for_room(self, session: AsyncSession, room_id: str) -> list[RoomSchedule]:
        """The room's schedules in the bound workspace, oldest first."""
        result = await session.execute(
            select(RoomSchedule)
            .where(
                RoomSchedule.tenant_id == require_tenant_id(),
                RoomSchedule.room_id == room_id,
            )
            .order_by(RoomSchedule.created_at, RoomSchedule.id)
        )
        return list(result.scalars())

    async def delete(self, session: AsyncSession, schedule: RoomSchedule) -> None:
        await session.delete(schedule)
        await session.flush()

    async def count_in_room(self, session: AsyncSession, room_id: str) -> int:
        """How many schedules the room holds in the bound workspace, paused and
        spent ones included."""
        result = await session.execute(
            select(func.count())
            .select_from(RoomSchedule)
            .where(
                RoomSchedule.tenant_id == require_tenant_id(),
                RoomSchedule.room_id == room_id,
            )
        )
        return int(result.scalar_one())

    async def count_in_workspace(self, session: AsyncSession) -> int:
        """How many schedules the bound workspace holds, paused and spent ones
        included."""
        result = await session.execute(
            select(func.count())
            .select_from(RoomSchedule)
            .where(RoomSchedule.tenant_id == require_tenant_id())
        )
        return int(result.scalar_one())

    async def due(
        self, session: AsyncSession, now: datetime, *, limit: int | None
    ) -> list[RoomSchedule]:
        """The bound workspace's unpaused schedules whose next run is at or
        before `now`, oldest due first: the first `limit` of them, or all with
        None."""
        result = await session.execute(
            select(RoomSchedule)
            .where(
                RoomSchedule.tenant_id == require_tenant_id(),
                RoomSchedule.paused.is_(False),
                RoomSchedule.next_run_at.is_not(None),
                RoomSchedule.next_run_at <= now,
            )
            .order_by(RoomSchedule.next_run_at, RoomSchedule.id)
            .limit(limit)
        )
        return list(result.scalars())

    async def claim(
        self,
        session: AsyncSession,
        schedule_id: str,
        *,
        due_at: datetime,
        next_run_at: datetime | None,
        fired_at: datetime,
    ) -> bool:
        """Take the run due at `due_at` by moving the schedule on to `next_run_at`.

        Whether this caller took it. The update matches only while the
        schedule still names `due_at`, so of several processes firing the same
        run exactly one sees a row change; the others find it already moved on.
        """
        result = await session.execute(
            update(RoomSchedule)
            .where(
                RoomSchedule.tenant_id == require_tenant_id(),
                RoomSchedule.id == schedule_id,
                RoomSchedule.next_run_at == due_at,
                RoomSchedule.paused.is_(False),
            )
            .values(next_run_at=next_run_at, last_run_at=fired_at)
            .execution_options(synchronize_session=False)
        )
        return int(result.rowcount or 0) == 1  # type: ignore[attr-defined]

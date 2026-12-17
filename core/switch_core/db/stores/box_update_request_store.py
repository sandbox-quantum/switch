"""A box's owner's update under way (`box_update_requests`), as the wake path
reads it: a message that would wake the box while it is being moved is held
(`visibility.box_update_now`). Nothing here commits; the caller does."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import BoxUpdateRequest

#: The longest a wake is held while the box is being moved.
WAKE_HOLD = timedelta(minutes=2)


async def hold_wake(session: AsyncSession, machine_id: str, now: datetime) -> bool:
    """Whether a wake of the box is held because its owner's update is moving
    it: for at most `WAKE_HOLD` from the first held wake. The box is woken
    once it's moved, so whatever asked is answered then. The caller holds the
    machine's lock and commits."""
    request: BoxUpdateRequest | None = await session.scalar(
        select(BoxUpdateRequest)
        .where(
            BoxUpdateRequest.machine_id == machine_id,
            BoxUpdateRequest.state == "restarting",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if request is None:
        return False
    if request.wake_held_at is None:
        request.wake_held_at = now
        request.updated_at = now
        return True
    return now - request.wake_held_at <= WAKE_HOLD

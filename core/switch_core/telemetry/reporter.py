"""The daily pass: the rooms that became active since the last one, and
pruning the claims that keep a session from being reported twice.

It sends no counts. Amplitude counts people, rooms, agents and workspaces
itself from the events (each carries its person and keyed ids), which is
right whatever date range a chart picks; a count sent once a day was not.

Anchored to a watermark rather than to uptime, so restarts do not change the
cadence. Every switch-core process runs this loop, so the watermark is claimed
before anything is sent: a conditional write moves it to now only while it is
still due, and only the process whose write took reports. Two processes
polling in the same minute would otherwise both report the same rooms.

The first pass reports no rooms: with no watermark, "first interaction since
then" means every room that ever went active, arriving at once.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TelemetrySnapshotWatermark
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.session_start import prune_session_start_claims
from switch_core.telemetry.snapshot import (
    NewlyActiveRoom,
    as_utc,
    newly_active_rooms,
)

logger = logging.getLogger(__name__)

# How long to wait before the first pass. Long enough that a restart loop
# cannot turn boot into a stream of passes, short enough that a developer
# switching telemetry on does not have to wait a day to see whether it works.
_FIRST_PASS_DELAY_SECONDS = 60.0

# How often to wake and ask whether a pass is due. Well under the interval
# itself, so a deployment that was down over its due time sends promptly on the
# next start rather than waiting a further full period.
_POLL_INTERVAL_SECONDS = 300.0


async def read_watermark(
    session_factory: async_sessionmaker[AsyncSession],
) -> datetime | None:
    """When the last daily pass ran, or None before the first."""
    async with session_factory() as session:
        row = (
            await session.execute(select(TelemetrySnapshotWatermark).limit(1))
        ).scalar_one_or_none()
    if row is None:
        return None
    stamp = row.last_sent_at
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp


class DailyReporter:
    """Runs the daily pass on a schedule."""

    def __init__(
        self,
        *,
        telemetry: TelemetryService,
        session_factory: async_sessionmaker[AsyncSession],
        interval_hours: float,
        installed_at: datetime | None,
    ) -> None:
        self._telemetry = telemetry
        self._session_factory = session_factory
        self._interval = timedelta(hours=interval_hours)
        self._installed_at = installed_at

    async def run_forever(self) -> None:
        await asyncio.sleep(_FIRST_PASS_DELAY_SECONDS)
        while True:
            try:
                await self.run_once_if_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                # One bad pass must not end the loop — a transient database
                # error would otherwise switch telemetry off for the life of
                # the process, silently.
                logger.exception("Daily telemetry pass failed")
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)

    async def run_once_if_due(self) -> bool:
        """Run the pass if one is due and no other process has claimed it.
        True if this process ran it."""
        now = datetime.now(UTC)
        last_sent = await self._read_watermark()
        if last_sent is not None and now - last_sent < self._interval:
            return False
        if not await self._claim(now, last_sent):
            return False
        # Once claimed, nothing hands the claim back, a shutdown cancelling
        # the pass included: the next pass would report every room already
        # reported, again.
        await self._report_window(now=now, since=last_sent)
        await self._prune(now)
        return True

    async def _prune(self, now: datetime) -> None:
        """Drop session start claims past their use, once a day. After the
        watermark, so a failure here can never make the pass go again; logged
        rather than raised, since the pass it rides on has already done its
        work."""
        try:
            pruned = await prune_session_start_claims(self._session_factory, now=now)
        except Exception:
            logger.exception("Pruning old session start claims failed")
            return
        if pruned:
            logger.info("Pruned %d session start claim(s) past their use", pruned)

    async def run_once(self, *, now: datetime, since: datetime | None) -> None:
        """Report the rooms that went live between `since` and `now`."""
        await self._report_window(now=now, since=since)

    async def _report_window(self, *, now: datetime, since: datetime | None) -> None:
        """The rooms that went live since the last pass.

        No exception leaves it: the watermark has already moved, so a room
        that could not be reported is given up, the trade the docstring on
        `newly_active_rooms` describes, which keeps "no room is reported
        twice" true.
        """
        try:
            # Skipped entirely on the first pass — see the module docstring.
            # Nor is a room that went live before reporting began: it was
            # used while nothing was being reported, and dating it then would
            # put an event before the deployment's install or opt-in.
            reporting_since = self._telemetry.reporting_since
            window_start = (
                since
                if since is None or reporting_since is None
                else max(as_utc(since), reporting_since)
            )
            active = (
                await newly_active_rooms(
                    self._session_factory,
                    since=window_start,
                    now=now,
                    excluded=self._telemetry.excluded,
                )
                if window_start is not None
                else []
            )

            if active:
                logger.info(
                    "Daily telemetry pass: %d room(s) became active", len(active)
                )

            # Dated when each room went live, not when this pass noticed: a
            # pass runs up to a day later, and a funnel times its steps from
            # the events' own times.
            for room in active:
                self._telemetry.emit_at(
                    "room_became_active",
                    room.first_active_at,
                    room_ref=room.room_id,
                    seconds_since_room_created=room.seconds_since_room_created,
                    bridge_platform=room.bridge_platform,
                    channel_type=room.channel_type,
                    agent_count=room.agent_count,
                    created_by_kind=room.created_by_kind,
                    console_chat=room.console_chat,
                )

            await self._report_first_room_active(active)
        except Exception:
            logger.exception(
                "Daily telemetry pass: newly-active rooms could not be reported "
                "for this window. Any room that went active in it is not "
                "reported at all — the next window starts after it."
            )

    async def _report_first_room_active(self, active: list[NewlyActiveRoom]) -> None:
        """The activation milestone: the first room a person actually used.

        Fires once, so all three of these are permanent if wrong. Measured and
        dated from the interaction, not from this pass, which is always late
        in the same direction. The *earliest* room, not the quickest. And
        user-created only, matching `first_room_created`.

        Not `emit_milestone`, because the elapsed time and the date come from
        the room rather than from now. This pass runs only while telemetry is
        on; a room first used while it was off is settled at the boot that
        switches it on (`deployment.settle_from_evidence`).
        """
        by_a_person = [room for room in active if room.created_by_kind == "user"]
        if not by_a_person or self._installed_at is None:
            return

        earliest = min(by_a_person, key=lambda room: room.first_active_at)
        elapsed = (
            earliest.first_active_at - as_utc(self._installed_at)
        ).total_seconds()
        if not await self._telemetry.take_milestone("first_room_active"):
            return
        self._telemetry.emit_at(
            "first_room_active",
            earliest.first_active_at,
            seconds_since_install=max(elapsed, 0.0),
            bridge_platform=earliest.bridge_platform,
            seconds_since_room_created=earliest.seconds_since_room_created,
        )

    async def _read_watermark(self) -> datetime | None:
        return await read_watermark(self._session_factory)

    async def _claim(self, now: datetime, last_sent: datetime | None) -> bool:
        """Move the watermark from `last_sent` to `now`, if no other process
        has moved it since this one read it. True if this process did."""
        async with self._session_factory() as session:
            if last_sent is None:
                result = await session.execute(
                    pg_insert(TelemetrySnapshotWatermark)
                    .values(id=1, last_sent_at=now)
                    .on_conflict_do_nothing(index_elements=["id"])
                    .returning(TelemetrySnapshotWatermark.id)
                )
            else:
                result = await session.execute(
                    update(TelemetrySnapshotWatermark)
                    .where(
                        TelemetrySnapshotWatermark.id == 1,
                        TelemetrySnapshotWatermark.last_sent_at == last_sent,
                    )
                    .values(last_sent_at=now)
                    .returning(TelemetrySnapshotWatermark.id)
                )
            claimed = result.first() is not None
            await session.commit()
        return claimed

"""Messages Switch posts to a room's agents on a timer.

A schedule is either a recurring cron rule read in its own timezone, or a
one-off moment. When one falls due, Switch posts its text in the room,
addressed to the schedule's agents and on behalf of its author, whoever last
set what it says or to whom, so each agent answers it as it would have
answered that person.

The loop is owned work (`own_room_schedules`): one process runs it at a
time, and a run is still claimed in the database before it is posted
(`RoomScheduleStore.claim`), so a process taking over while the last one is
stopping cannot post it twice. The claim is committed before the post, so a
process that stops between the two leaves that run unsent rather than risk
sending it a second time.

Each run asks again whether its author may still change the room's settings
(its owner, a room admin or the operator), the gate that let them set it. One
whose author may not is paused and the room told, so a schedule never goes on
speaking for someone who has lost the room.

A run missed while no process was running is sent once, late, and says so;
the runs before it are not replayed, since the next one is worked out from
the moment the late one went out. An agent that has left the room is no
longer addressed, and a schedule with none of its agents left is paused and
the room told why.

What one room and one workspace may hold is capped (`ScheduleLimits`), on
the gateway route and the agent tool alike, since both set a schedule through
`addressed_first_run`. A schedule kept from before a cap was lowered goes on
firing as it is, and is held to the caps when it is next edited. Its posts
draw on an allowance per room (`RoomPostAllowance`); a run that finds it spent
is skipped, not retried, and the schedule keeps when and why for its author
to see. Each pass fires at most a set number of runs per workspace, so one
workspace's backlog waits for later passes rather than holding up the others.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cronsim import CronSim, CronSimError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import room_admins, room_policy
from switch_core.archived_workspace import is_archived
from switch_core.authz import Principal
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import OnBehalfOf
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.models import Room, RoomSchedule, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_schedule_store import RoomScheduleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.db.tenant_lookup import tenants_with_room_schedules_due
from switch_core.ownership import Fence, OwnedKind, Ownership
from switch_core.room_policy import RoomCaller
from switch_core.room_read_only import read_only_state
from switch_core.telemetry import TelemetryService, emit_after_commit, emit_safely
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.origins import is_buddy
from switch_core.tenant_context import no_tenant

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

logger = logging.getLogger(__name__)

FIRE_INTERVAL_SECONDS = 10.0
SCHEDULER_KIND = "room_schedules"
SCHEDULER_KEY = "all"
# A run sent this long after it was due says it is late: past one pass of the
# loop, it was held up by something other than the loop's own interval.
LATE_AFTER = timedelta(minutes=2)


# One platform message (Telegram's limit, the smallest): a schedule asks its
# agents something, it is not a way to post documents on a timer.
TEXT_LIMIT = 4000

# How many upcoming runs of a cron rule are read for the closest two. A rule
# whose runs only come closer further out than this (the night the clocks go
# forward, say) is let through; the room's allowance still holds its posts.
_RUNS_SAMPLED = 200


@dataclass(frozen=True)
class ScheduleLimits:
    """What schedules may do: how many one room and one workspace hold, how
    many agents one addresses, how close its runs fall, and how fast one
    room's scheduled posts and one workspace's runs go out (`config.py`)."""

    per_room: int
    per_workspace: int
    max_agents: int
    min_interval: timedelta
    posts_burst: int
    posts_per_minute: float
    runs_per_workspace_per_pass: int

    @classmethod
    def from_config(cls, config: SwitchConfig) -> ScheduleLimits:
        return cls(
            per_room=config.room_schedules_per_room,
            per_workspace=config.room_schedules_per_workspace,
            max_agents=config.room_schedule_max_agents,
            min_interval=timedelta(seconds=config.room_schedule_min_interval_seconds),
            posts_burst=config.room_schedule_posts_burst,
            posts_per_minute=config.room_schedule_posts_per_minute,
            runs_per_workspace_per_pass=config.room_schedule_runs_per_workspace_per_pass,
        )


class ScheduleError(ValueError):
    """A schedule that cannot be kept as given, said in terms its author can fix."""


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ScheduleError(f"Unknown timezone {name!r}.") from e


def next_cron_run(cron: str, timezone: str, after: datetime) -> datetime:
    """The first moment after `after` that `cron` names, read as wall-clock time in `timezone`.

    A time the clocks skip (02:30 on the morning they go forward) runs at the
    first moment after the gap, and one they repeat runs once.
    """
    try:
        upcoming = CronSim(cron, after.astimezone(zone(timezone)))
        return next(upcoming).astimezone(UTC)
    except CronSimError as e:
        raise ScheduleError(f"{cron!r} is not a cron rule: {e}") from e
    except StopIteration as e:
        raise ScheduleError(f"{cron!r} never comes round again.") from e


def first_run(
    *, cron: str | None, run_at: datetime | None, timezone: str, now: datetime
) -> datetime:
    """When a schedule with this timing first fires, checking the timing is one Switch can keep."""
    zone(timezone)
    if (cron is None) == (run_at is None):
        raise ScheduleError("Give a schedule either a cron rule or a one-off time.")
    if cron is not None:
        return next_cron_run(cron, timezone, now)
    assert run_at is not None
    if run_at.tzinfo is None:
        raise ScheduleError("A one-off time needs its timezone offset.")
    if run_at <= now:
        raise ScheduleError("A one-off time has to be in the future.")
    return run_at.astimezone(UTC)


def require_spacing(
    cron: str, timezone: str, now: datetime, min_interval: timedelta
) -> None:
    """Raise `ScheduleError` for a rule two of whose next `_RUNS_SAMPLED` runs
    fall closer together than `min_interval`."""
    try:
        upcoming = CronSim(cron, now.astimezone(zone(timezone)))
        previous = next(upcoming)
        for _ in range(_RUNS_SAMPLED - 1):
            following = next(upcoming)
            if following - previous < min_interval:
                raise ScheduleError(
                    f"{cron!r} runs {_spoken(following - previous)} apart, and a "
                    f"schedule may run at most once every {_spoken(min_interval)}."
                )
            previous = following
    except CronSimError as e:
        raise ScheduleError(f"{cron!r} is not a cron rule: {e}") from e
    except StopIteration:
        return


def _spoken(gap: timedelta) -> str:
    minutes = int(gap.total_seconds() // 60)
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


async def addressed_first_run(
    session: AsyncSession,
    rooms: RoomStore,
    room_id: str,
    *,
    agent_ids: list[str],
    cron: str | None,
    run_at: datetime | None,
    timezone: str,
    now: datetime,
    limits: ScheduleLimits,
    adding: bool,
) -> datetime:
    """When a schedule set this way first fires, once every agent it addresses
    is known to be in its room and it keeps to `limits`. The one check Console
    and an agent's tools both go through. `adding` is whether it is a new
    schedule, counted against the room's and the workspace's caps; an edit
    replaces one already counted."""
    distinct = set(agent_ids)
    if len(distinct) > limits.max_agents:
        raise ScheduleError(
            f"A schedule may address at most {limits.max_agents} agents; this one "
            f"names {len(distinct)}. Split it into several, or address fewer."
        )
    present = set(await rooms.get_agent_ids(session, room_id))
    missing = [agent_id for agent_id in agent_ids if agent_id not in present]
    if missing:
        raise ScheduleError(
            "A schedule can only address agents in its room. Not here: "
            + ", ".join(missing)
        )
    if adding:
        schedules = RoomScheduleStore()
        if await schedules.count_in_room(session, room_id) >= limits.per_room:
            raise ScheduleError(
                f"This room already has {limits.per_room} schedules, the most one "
                "room may hold. Delete one it no longer needs first."
            )
        if await schedules.count_in_workspace(session) >= limits.per_workspace:
            raise ScheduleError(
                f"This workspace already has {limits.per_workspace} schedules, the "
                "most one workspace may hold. Delete some it no longer needs first."
            )
    first = first_run(cron=cron, run_at=run_at, timezone=timezone, now=now)
    if cron is not None:
        require_spacing(cron, timezone, now, limits.min_interval)
    return first


# Past this many rooms, the ones whose allowance has refilled are forgotten:
# a full allowance is what a room not yet seen gets anyway.
_FORGET_ROOMS_PAST = 10_000


class RoomPostAllowance:
    """How fast one room's scheduled posts may go out: `burst` at once, then
    `per_minute`, as a token bucket per room kept by the process running the
    loop. Apart from the allowance each sender's own messages draw on
    (`delivery/send_limits.py`): a scheduled post is the platform's."""

    def __init__(
        self, *, burst: int, per_minute: float, clock: Callable[[], float]
    ) -> None:
        self._burst = burst
        self._per_second = per_minute / 60
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._forget_past = _FORGET_ROOMS_PAST

    def take(self, room_id: str) -> bool:
        """Draw one post for `room_id`: whether there was one to draw."""
        now = self._clock()
        tokens, updated = self._buckets.get(room_id, (float(self._burst), now))
        tokens = min(self._burst, tokens + (now - updated) * self._per_second)
        taken = tokens >= 1
        self._buckets[room_id] = (tokens - 1 if taken else tokens, now)
        if len(self._buckets) > self._forget_past:
            self._forget_full(now)
        return taken

    def refusal(self) -> str:
        return (
            "Skipped: this room's scheduled posts came faster than Switch sends "
            f"them ({self._burst} at once, then {self._per_second * 60:g} a minute)."
        )

    def _forget_full(self, now: float) -> None:
        refill = self._burst / self._per_second
        self._buckets = {
            room_id: bucket
            for room_id, bucket in self._buckets.items()
            if now - bucket[1] < refill
        }
        self._forget_past = max(_FORGET_ROOMS_PAST, 2 * len(self._buckets))


def scheduled_text(
    schedule: RoomSchedule, agent_names: list[str], *, due_at: datetime, now: datetime
) -> str:
    """What is posted for one run: the agents addressed, the text, and a note if it is late."""
    mentions = " ".join(f"@{name}" for name in agent_names)
    text = f"{mentions} {schedule.text}"
    if now - due_at < LATE_AFTER:
        return text
    local = due_at.astimezone(zone(schedule.timezone))
    return (
        f"{text}\n\n(Scheduled for {local:%Y-%m-%d %H:%M} {schedule.timezone}; "
        "sent late because Switch was not running then.)"
    )


async def skip_missed_runs(
    session: AsyncSession, schedules: RoomScheduleStore, now: datetime
) -> int:
    """Move every schedule of the bound workspace that came due while nothing
    could send it on to its next run after `now`, as resuming a paused one
    does: a recurring schedule to its next time, and a one-off that has gone
    by to none, unsent. For a workspace restored after being archived, whose
    schedules did not fire meanwhile (`RoomScheduler.fire_due`). Returns how
    many were moved; the caller commits."""
    missed = await schedules.due(session, now, limit=None)
    for schedule in missed:
        schedule.next_run_at = (
            next_cron_run(schedule.cron, schedule.timezone, now)
            if schedule.cron is not None
            else None
        )
    await session.flush()
    return len(missed)


def schedule_kind(schedule: RoomSchedule) -> str:
    """`recurring` for a cron rule, `once` for a set moment (telemetry)."""
    return "recurring" if schedule.cron is not None else "once"


async def _set_by_buddy(session: AsyncSession, schedule: RoomSchedule) -> bool:
    """Whether a switch-buddy set the schedule up, for telemetry; False when it
    cannot be read, which must never fail the change being reported."""
    try:
        return await is_buddy(session, schedule.author_agent_id)
    except Exception:
        logger.warning(
            "Could not read whether schedule %s's agent is a switch-buddy",
            schedule.id,
            exc_info=True,
        )
        return False


async def report_schedule_created(
    session: AsyncSession, telemetry: TelemetryService | None, schedule: RoomSchedule
) -> None:
    """`room_schedule_created`, once `session` commits."""
    if telemetry is None or not telemetry.enabled:
        return
    emit_after_commit(
        session,
        telemetry,
        "room_schedule_created",
        {
            "schedule_kind": schedule_kind(schedule),
            "set_by": "agent" if schedule.author_agent_id is not None else "user",
            "by_buddy": await _set_by_buddy(session, schedule),
            "agent_count": len(schedule.agent_ids),
        },
    )


async def report_schedule_removed(
    session: AsyncSession,
    telemetry: TelemetryService | None,
    schedule: RoomSchedule,
    *,
    change: str,
    removed_by: str,
) -> None:
    """`room_schedule_removed` (`change` deleted or paused), once `session`
    commits. Read before a delete, while the row is still there."""
    if telemetry is None or not telemetry.enabled:
        return
    emit_after_commit(
        session,
        telemetry,
        "room_schedule_removed",
        {
            "change": change,
            "removed_by": removed_by,
            "schedule_kind": schedule_kind(schedule),
            "by_buddy": await _set_by_buddy(session, schedule),
            "age_days": age_days(schedule.created_at),
        },
    )


def own_room_schedules(
    ownership: Ownership,
    session_factory: async_sessionmaker[AsyncSession],
    client_lifecycle: ClientLifecycleService,
    limits: ScheduleLimits,
    telemetry: TelemetryService | None = None,
) -> OwnedKind:
    """Register the scheduler as owned work, wanted by this process; it runs
    here only while this process holds it.

    Every process has each tenant's admin actor, so whichever owns it can post
    for all of them. Each run is still claimed in the database before it is
    posted, so the moment two processes overlap as ownership moves posts it
    once.
    """
    scheduler = RoomScheduler(
        session_factory, client_lifecycle, limits, telemetry, clock=time.monotonic
    )
    running: dict[str, asyncio.Task[None]] = {}

    def launch(key: str) -> None:
        task = asyncio.create_task(scheduler.run(), name="room-schedules")
        running[key] = task
        task.add_done_callback(lambda done: ended(key, done))

    def ended(key: str, task: asyncio.Task[None]) -> None:
        if task.cancelled() or running.get(key) is not task:
            return
        logger.error(
            "The room scheduler stopped unexpectedly; restarting",
            exc_info=task.exception(),
        )
        launch(key)

    async def start(key: str, fence: Fence) -> None:
        launch(key)

    async def stop(key: str) -> None:
        task = running.pop(key, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    kind = ownership.kind(SCHEDULER_KIND, start=start, stop=stop)
    kind.want(SCHEDULER_KEY)
    return kind


class RoomScheduler:
    """Posts each due run of every tenant's schedules, claiming each in the database first."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client_lifecycle: ClientLifecycleService,
        limits: ScheduleLimits,
        telemetry: TelemetryService | None = None,
        *,
        clock: Callable[[], float],
    ) -> None:
        self._sessions = session_factory
        self._lifecycle = client_lifecycle
        self._limits = limits
        self._allowance = RoomPostAllowance(
            burst=limits.posts_burst, per_minute=limits.posts_per_minute, clock=clock
        )
        self._telemetry = telemetry
        self._schedules = RoomScheduleStore()
        self._rooms = RoomStore()
        self._agents = AgentStore()
        self._users = UserStore()

    async def run(self) -> None:
        with no_tenant():
            while True:
                await asyncio.sleep(FIRE_INTERVAL_SECONDS)
                try:
                    await self.fire_due(await self._database_now())
                except Exception:
                    logger.exception("Firing room schedules failed")

    async def _may_manage(self, db: AsyncSession, room: Room, creator: User) -> bool:
        """Whether a schedule's author may still change the room's settings
        (`room_policy`'s `configure`): its owner, a room admin, or the
        operator. A workspace admin who set one up in a room they do not own
        or administer may not, and the schedule pauses at its next run."""
        where = await room_admins.standing(db, self._rooms, room.id, creator.id)
        return room_policy.allows(
            RoomCaller(
                Principal(
                    creator.id,
                    is_admin=await self._users.administers(db, creator),
                    is_operator=creator.role == "admin",
                ),
                in_room=where.in_room,
                room_admin=where.room_admin,
            ),
            room,
            "configure",
        )

    async def _database_now(self) -> datetime:
        """The database's clock, which every pod shares, so whichever pod owns
        the loop sends a run at the same moment; a pod's own clock can drift."""
        async with self._sessions() as db:
            return (await db.execute(select(func.now()))).scalar_one()

    async def fire_due(self, now: datetime) -> None:
        """One pass over every tenant with a run due by `now`: post each one
        this process claims."""
        for tenant_id in await tenants_with_room_schedules_due(self._sessions, now):
            admin = next(
                (
                    client
                    for client in self._lifecycle.get_by_type("admin", tenant_id)
                    if isinstance(client, SystemActor)
                ),
                None,
            )
            # Claimed here and not posted would be a run lost, so a process
            # that cannot post for the tenant leaves its runs to one that can.
            if admin is None:
                continue
            async with tenant_session(self._sessions, tenant_id) as db:
                # An archived workspace's schedules wait; the runs missed are
                # skipped when it is restored (`skip_missed_runs`).
                if await is_archived(db, tenant_id):
                    continue
                due = await self._schedules.due(
                    db, now, limit=self._limits.runs_per_workspace_per_pass
                )
            for schedule in due:
                try:
                    await self._fire(tenant_id, admin, schedule, now)
                except Exception:
                    # One schedule's failure must not hold up the others.
                    logger.exception(
                        "Room schedule %s failed to fire in tenant %s",
                        schedule.id,
                        tenant_id,
                    )

    async def _fire(
        self, tenant_id: str, admin: SystemActor, schedule: RoomSchedule, now: datetime
    ) -> None:
        due_at = schedule.next_run_at
        assert due_at is not None
        following = (
            next_cron_run(schedule.cron, schedule.timezone, now)
            if schedule.cron is not None
            else None
        )
        async with tenant_session(self._sessions, tenant_id) as db:
            # Asked again where the run is claimed: the workspace may have
            # been archived since `fire_due` read it.
            if await is_archived(db, tenant_id):
                return
            if not await self._schedules.claim(
                db, schedule.id, due_at=due_at, next_run_at=following, fired_at=now
            ):
                return
            room = await self._rooms.get(db, schedule.room_id)
            creator = await self._users.get(db, schedule.author_id)
            # The gate that let the author set it, asked again: a schedule must
            # not go on speaking for someone who has since lost the room.
            may_speak = (
                room is not None
                and creator is not None
                and await self._may_manage(db, room, creator)
            )
            present = set(await self._rooms.get_agent_ids(db, schedule.room_id))
            # One an agent set speaks as that agent, while it is still here.
            setter = (
                await self._agents.get(db, schedule.author_agent_id)
                if schedule.author_agent_id is not None
                else None
            )
            setter_gone = schedule.author_agent_id is not None and (
                setter is None or setter.id not in present
            )
            names = [
                agent.name
                for agent_id in schedule.agent_ids
                if agent_id in present
                and (agent := await self._agents.get(db, agent_id)) is not None
            ]
            by_buddy = (
                await _set_by_buddy(db, schedule)
                if self._telemetry is not None and self._telemetry.enabled
                else False
            )
            pausing = not may_speak or setter_gone or not names
            refused = (
                not pausing
                and room is not None
                and read_only_state(room) is None
                and not self._allowance.take(room.id)
            )
            if pausing or refused:
                stored = await self._schedules.get(db, schedule.id)
                assert stored is not None
                if pausing:
                    stored.paused = True
                else:
                    stored.last_skipped_at = now
                    stored.last_skip_reason = self._allowance.refusal()
            await db.commit()
        if room is None or creator is None:
            raise RuntimeError(
                f"Schedule {schedule.id} lost its room or its author after claiming a run"
            )
        if refused:
            logger.warning(
                "Skipped the run of room schedule %s due at %s: room %s's "
                "allowance for scheduled posts is spent",
                schedule.id,
                due_at.isoformat(),
                room.id,
            )
            self._report_fired(
                schedule, by_buddy, "skipped", "room_allowance", due_at, now
            )
            return
        state = read_only_state(room)
        if state is not None:
            # The run is claimed and not posted: a frozen or archived room
            # takes no kickoff (`room_read_only.py`), and the schedule picks up
            # again at its next run once the room takes posts.
            logger.warning(
                "Skipped the run of room schedule %s due at %s: room %s is %s",
                schedule.id,
                due_at.isoformat(),
                room.id,
                state,
            )
            self._report_fired(
                schedule, by_buddy, "skipped", "room_read_only", due_at, now
            )
            return
        if not may_speak:
            logger.warning(
                "Paused room schedule %s: its author %s may no longer manage room %s",
                schedule.id,
                creator.id,
                room.id,
            )
            await admin.send_notice(
                room.transport_room_id,
                f"Paused a schedule: {creator.name}, who it speaks for, may no longer "
                "manage this room. Someone who may can edit it to take it over, then resume it.",
            )
            self._report_fired(
                schedule, by_buddy, "paused", "author_lost_room", due_at, now
            )
            return
        if setter_gone:
            logger.warning(
                "Paused room schedule %s: the agent that set it is not in room %s",
                schedule.id,
                room.id,
            )
            await admin.send_notice(
                room.transport_room_id,
                "Paused a schedule: the agent that set it up is no longer in this room.",
            )
            self._report_fired(schedule, by_buddy, "paused", "setter_left", due_at, now)
            return
        if not names:
            logger.warning(
                "Paused room schedule %s: none of its agents are in room %s",
                schedule.id,
                room.id,
            )
            await admin.send_notice(
                room.transport_room_id,
                "Paused a schedule: none of the agents it was for are in this room any more.",
            )
            self._report_fired(schedule, by_buddy, "paused", "no_agents", due_at, now)
            return
        await admin.send_platform_message(
            room.transport_room_id,
            scheduled_text(schedule, names, due_at=due_at, now=now),
            on_behalf_of=(
                OnBehalfOf(creator.id, setter.name, setter.id)
                if setter is not None
                else OnBehalfOf(creator.id, creator.name)
            ),
            schedule_id=schedule.id,
            room_only=schedule.quiet,
        )
        self._report_fired(schedule, by_buddy, "posted", "none", due_at, now)

    def _report_fired(
        self,
        schedule: RoomSchedule,
        by_buddy: bool,
        outcome: str,
        reason: str,
        due_at: datetime,
        now: datetime,
    ) -> None:
        """`room_schedule_fired`, for a run already claimed and acted on."""
        emit_safely(
            self._telemetry,
            "room_schedule_fired",
            {
                "outcome": outcome,
                "reason": reason,
                "schedule_kind": schedule_kind(schedule),
                "by_buddy": by_buddy,
                "late": now - due_at > LATE_AFTER,
            },
        )

"""Room schedules: when each run falls, and how it is posted when it does."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import OnBehalfOf
from switch_core.config import SwitchConfig
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    Room,
    RoomSchedule,
    Tenant,
    User,
)
from switch_core.db.stores.room_schedule_store import RoomScheduleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_schedules import (
    RoomPostAllowance,
    RoomScheduler,
    ScheduleError,
    ScheduleLimits,
    first_run,
    next_cron_run,
    require_spacing,
    scheduled_text,
    skip_missed_runs,
)
from switch_core.tenant_context import tenant_scope

LONDON = "Europe/London"


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ── When a run falls ─────────────────────────────────────────────────────────


def test_a_weekday_rule_skips_the_weekend_in_its_own_timezone() -> None:
    # Friday 27 March 2026, 10:00 in London (still GMT).
    after = _utc(2026, 3, 27, 10, 0)
    assert next_cron_run("0 9 * * 1-5", LONDON, after) == _utc(2026, 3, 30, 8, 0)


def test_a_time_the_clocks_skip_runs_once_they_have_gone_forward() -> None:
    # 01:30 does not exist in London on 29 March 2026.
    after = _utc(2026, 3, 28, 12, 0)
    assert next_cron_run("30 1 * * *", LONDON, after) == _utc(2026, 3, 29, 1, 0)


def test_a_time_the_clocks_repeat_runs_once() -> None:
    # 01:30 happens twice in London on 25 October 2026.
    first = next_cron_run("30 1 * * *", LONDON, _utc(2026, 10, 24, 12, 0))
    after_it = next_cron_run("30 1 * * *", LONDON, first)
    assert first == _utc(2026, 10, 25, 0, 30)
    assert after_it == _utc(2026, 10, 26, 1, 30)


@pytest.mark.parametrize(
    ("timing", "said"),
    [
        (
            {"cron": "0 9 * * *", "run_at": None, "timezone": "Mars/Olympus"},
            "Unknown timezone",
        ),
        ({"cron": "not a rule", "run_at": None, "timezone": LONDON}, "not a cron rule"),
        ({"cron": None, "run_at": None, "timezone": LONDON}, "either a cron rule"),
        (
            {
                "cron": "0 9 * * *",
                "run_at": _utc(2026, 12, 1, 9, 0),
                "timezone": LONDON,
            },
            "either a cron rule",
        ),
        (
            {"cron": None, "run_at": datetime(2026, 12, 1, 9, 0), "timezone": LONDON},
            "timezone offset",
        ),
        (
            {"cron": None, "run_at": _utc(2026, 1, 1, 9, 0), "timezone": LONDON},
            "in the future",
        ),
    ],
)
def test_a_timing_switch_cannot_keep_is_refused_in_words_its_author_can_fix(
    timing: dict[str, Any], said: str
) -> None:
    with pytest.raises(ScheduleError, match=said):
        first_run(**timing, now=_utc(2026, 11, 4, 9, 0))


def test_a_one_off_first_runs_at_its_own_moment() -> None:
    at = datetime.fromisoformat("2026-12-01T09:00:00+01:00")
    assert first_run(
        cron=None, run_at=at, timezone=LONDON, now=_utc(2026, 11, 4, 9, 0)
    ) == (_utc(2026, 12, 1, 8, 0))


def test_a_run_on_time_is_just_its_text_addressed() -> None:
    schedule = RoomSchedule(text="Summarise new issues.", timezone=LONDON)
    due = _utc(2026, 11, 4, 9, 0)
    assert (
        scheduled_text(schedule, ["triage"], due_at=due, now=due + timedelta(seconds=9))
        == "@triage Summarise new issues."
    )


def test_a_late_run_says_when_it_was_for() -> None:
    schedule = RoomSchedule(text="Summarise new issues.", timezone=LONDON)
    due = _utc(2026, 11, 4, 9, 0)
    text = scheduled_text(
        schedule, ["triage", "repro"], due_at=due, now=due + timedelta(hours=3)
    )
    assert text.startswith("@triage @repro Summarise new issues.")
    assert "Scheduled for 2026-11-04 09:00 Europe/London; sent late" in text


# ── Posting a run ────────────────────────────────────────────────────────────


class _Admin(SystemActor):
    """The platform's poster, recording what it was asked to send."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, str, OnBehalfOf | None]] = []
        # Per post: the schedule it marks and whether it stays in Switch.
        self.marks: list[tuple[str | None, bool]] = []
        self.notices: list[tuple[str, str]] = []

    async def send_platform_message(  # type: ignore[override]
        self,
        room_id: str,
        body: str,
        *,
        on_behalf_of: OnBehalfOf | None = None,
        schedule_id: str | None = None,
        room_only: bool = False,
        **_: Any,
    ) -> str:
        self.posts.append((room_id, body, on_behalf_of))
        self.marks.append((schedule_id, room_only))
        return f"$posted-{len(self.posts)}"

    async def send_notice(self, room_id: str, body: str) -> None:
        self.notices.append((room_id, body))


class _Lifecycle:
    def __init__(self, admins: dict[str, _Admin]) -> None:
        self._admins = admins

    def get_by_type(self, client_type: str, tenant_id: str) -> list[Any]:
        admin = self._admins.get(tenant_id)
        if client_type == "admin" and admin is not None:
            return [admin]
        return []


def _scheduler(
    session_factory: async_sessionmaker[AsyncSession],
    admin: _Admin | None,
    *,
    others: dict[str, _Admin] | None = None,
    **limits: object,
) -> RoomScheduler:
    admins = {TENANT_ZERO_ID: admin} if admin is not None else {}
    return RoomScheduler(
        session_factory,
        _Lifecycle({**admins, **(others or {})}),  # type: ignore[arg-type]
        ScheduleLimits.from_config(SwitchConfig.model_construct(**limits)),
        clock=lambda: 0.0,
    )


async def _agent_in(session: AsyncSession, room: Room, name: str) -> Agent:
    slug = uuid.uuid4().hex[:8]
    owner = User(name=slug, email=f"{slug}@test", role="user", password_hash="x")
    session.add(owner)
    await session.flush()
    api_key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{slug}",
        encrypted_key="enc",
        label=slug,
        type="agent",
    )
    client = Client(transport_user_id=f"@{name}:test", display_name=name, type="agent")
    session.add_all([api_key, client])
    await session.flush()
    agent = Agent(
        name=name,
        description="",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=api_key.id,
        owner_id=owner.id,
    )
    session.add(agent)
    await session.flush()
    await RoomStore().add_agents(session, room.id, [agent.id])
    return agent


async def _schedule(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    agents: tuple[str, ...] = ("triage",),
    in_room: tuple[str, ...] = ("triage",),
    cron: str | None = "0 9 * * *",
    due_at: datetime,
    author_owns_room: bool = True,
    setter: str | None = None,
    author_email: str = "priya@test",
    quiet: bool = False,
) -> tuple[str, str, str]:
    """A room holding `in_room`, and a schedule in it for `agents`, set by
    the room's owner unless `author_owns_room` is false.

    The room's transport id, the schedule's id and its author's id."""
    async with session_factory() as session:
        author = User(name="Priya", email=author_email, role="user", password_hash="x")
        session.add(author)
        await session.flush()
        room = Room(
            transport_room_id="!standup:test",
            name="standup",
            description="",
            owner_id=author.id if author_owns_room else None,
        )
        session.add(room)
        await session.flush()
        ids = {name: (await _agent_in(session, room, name)).id for name in in_room}
        if setter is not None and setter not in ids:
            # An agent that set it up and has since left: it is in another room.
            elsewhere = Room(
                transport_room_id="!elsewhere:test", name="elsewhere", description=""
            )
            session.add(elsewhere)
            await session.flush()
            ids[setter] = (await _agent_in(session, elsewhere, setter)).id
        schedule = await RoomScheduleStore().create(
            session,
            RoomSchedule(
                room_id=room.id,
                author_id=author.id,
                author_agent_id=ids[setter] if setter is not None else None,
                agent_ids=[ids.get(name, f"gone-{name}") for name in agents],
                text="Summarise the new issues.",
                cron=cron,
                run_at=None if cron else due_at,
                timezone=LONDON,
                paused=False,
                quiet=quiet,
                next_run_at=due_at,
            ),
        )
        await session.commit()
        return room.transport_room_id, schedule.id, author.id


async def _stored(
    session_factory: async_sessionmaker[AsyncSession], schedule_id: str
) -> RoomSchedule:
    async with session_factory() as session:
        schedule = await RoomScheduleStore().get(session, schedule_id)
    assert schedule is not None
    return schedule


async def test_a_due_run_is_posted_to_its_agents_on_behalf_of_its_author(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    room, schedule_id, author = await _schedule(session_factory, due_at=due)
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due + timedelta(seconds=5))

    assert admin.posts == [
        (room, "@triage Summarise the new issues.", OnBehalfOf(author, "Priya"))
    ]
    assert admin.marks == [(schedule_id, False)]
    stored = await _stored(session_factory, schedule_id)
    assert stored.next_run_at == _utc(2026, 11, 5, 9, 0)
    assert stored.last_run_at == due + timedelta(seconds=5)


async def test_a_quiet_schedules_run_is_kept_in_switch(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    room, schedule_id, author = await _schedule(session_factory, due_at=due, quiet=True)
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due)

    assert admin.posts == [
        (room, "@triage Summarise the new issues.", OnBehalfOf(author, "Priya"))
    ]
    assert admin.marks == [(schedule_id, True)]


async def test_two_processes_firing_at_once_post_a_run_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    await _schedule(session_factory, due_at=due)
    first, second = _Admin(), _Admin()

    await asyncio.gather(
        _scheduler(session_factory, first).fire_due(due),
        _scheduler(session_factory, second).fire_due(due),
    )

    assert len(first.posts) + len(second.posts) == 1


async def test_a_one_off_is_posted_once_and_not_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    _, schedule_id, _ = await _schedule(session_factory, cron=None, due_at=due)
    admin = _Admin()
    scheduler = _scheduler(session_factory, admin)

    await scheduler.fire_due(due)
    await scheduler.fire_due(due + timedelta(days=1))

    assert len(admin.posts) == 1
    assert (await _stored(session_factory, schedule_id)).next_run_at is None


async def test_a_run_missed_while_switch_was_down_is_sent_once_late(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 2, 9, 0)
    back = _utc(2026, 11, 4, 14, 0)
    _, schedule_id, _ = await _schedule(session_factory, due_at=due)
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(back)

    [(_, body, _)] = admin.posts
    assert "Scheduled for 2026-11-02 09:00 Europe/London; sent late" in body
    assert (await _stored(session_factory, schedule_id)).next_run_at == _utc(
        2026, 11, 5, 9, 0
    )


async def test_an_agent_that_left_the_room_is_no_longer_addressed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    await _schedule(
        session_factory, agents=("triage", "repro"), in_room=("triage",), due_at=due
    )
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due)

    [(_, body, _)] = admin.posts
    assert body == "@triage Summarise the new issues."


async def test_a_schedule_with_none_of_its_agents_left_is_paused_and_the_room_told(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    room, schedule_id, _ = await _schedule(
        session_factory, agents=("repro",), in_room=("triage",), due_at=due
    )
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due)

    assert admin.posts == []
    [(told, notice)] = admin.notices
    assert told == room and "Paused a schedule" in notice
    assert (await _stored(session_factory, schedule_id)).paused is True


async def test_a_schedule_whose_author_lost_the_room_is_paused_and_the_room_told(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    room, schedule_id, _ = await _schedule(
        session_factory, due_at=due, author_owns_room=False
    )
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due)

    assert admin.posts == []
    [(told, notice)] = admin.notices
    assert told == room and "Priya, who it speaks for, may no longer manage" in notice
    assert (await _stored(session_factory, schedule_id)).paused is True


async def test_a_schedule_an_agent_set_up_is_posted_as_that_agent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    room, _, author = await _schedule(
        session_factory, in_room=("triage", "minder"), setter="minder", due_at=due
    )
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due)

    [(posted_in, body, speaker)] = admin.posts
    assert (posted_in, body) == (room, "@triage Summarise the new issues.")
    assert speaker is not None
    assert (speaker.user_id, speaker.name) == (author, "minder")
    assert speaker.agent_id is not None


async def test_a_schedule_whose_agent_left_the_room_is_paused_and_the_room_told(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    room, schedule_id, _ = await _schedule(session_factory, setter="minder", due_at=due)
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due)

    assert admin.posts == []
    [(told, notice)] = admin.notices
    assert told == room and "the agent that set it up is no longer" in notice
    assert (await _stored(session_factory, schedule_id)).paused is True


async def test_a_process_that_cannot_post_leaves_the_run_for_one_that_can(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    _, schedule_id, _ = await _schedule(session_factory, due_at=due)

    await _scheduler(session_factory, None).fire_due(due)

    assert (await _stored(session_factory, schedule_id)).next_run_at == due


async def _archive_the_workspace(
    session_factory: async_sessionmaker[AsyncSession], at: datetime
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(Tenant).where(Tenant.id == TENANT_ZERO_ID).values(archived_at=at)
        )
        await session.commit()


async def test_an_archived_workspaces_runs_are_not_posted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    _, schedule_id, _ = await _schedule(session_factory, due_at=due)
    await _archive_the_workspace(session_factory, due - timedelta(days=1))
    admin = _Admin()

    await _scheduler(session_factory, admin).fire_due(due)

    assert admin.posts == []
    assert admin.notices == []
    assert (await _stored(session_factory, schedule_id)).next_run_at == due


async def test_a_run_read_before_an_archive_is_not_claimed_after_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Archived between `fire_due` reading the runs due and the run being
    claimed: it is left due, for the restore to skip."""
    due = _utc(2026, 11, 4, 9, 0)
    _, schedule_id, _ = await _schedule(session_factory, due_at=due)
    schedule = await _stored(session_factory, schedule_id)
    await _archive_the_workspace(session_factory, due)
    admin = _Admin()

    await _scheduler(session_factory, admin)._fire(
        TENANT_ZERO_ID,
        admin,  # type: ignore[arg-type]
        schedule,
        due,
    )

    assert admin.posts == []
    assert (await _stored(session_factory, schedule_id)).next_run_at == due


async def test_runs_missed_while_archived_are_skipped_as_for_a_paused_schedule(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """What Restore does: a recurring schedule moves to its next run after
    now and a one-off that has gone by to none, both unsent; a paused one and
    one not yet due are left as they are."""
    missed = _utc(2026, 11, 2, 9, 0)
    now = _utc(2026, 11, 4, 14, 0)
    later = _utc(2026, 11, 20, 9, 0)
    _, recurring_id, author_id = await _schedule(session_factory, due_at=missed)
    room_id = (await _stored(session_factory, recurring_id)).room_id
    store = RoomScheduleStore()

    async def another(*, cron: str | None, due_at: datetime, paused: bool) -> str:
        async with session_factory() as session:
            schedule = await store.create(
                session,
                RoomSchedule(
                    room_id=room_id,
                    author_id=author_id,
                    agent_ids=[],
                    text="Another.",
                    cron=cron,
                    run_at=None if cron else due_at,
                    timezone=LONDON,
                    paused=paused,
                    next_run_at=due_at,
                ),
            )
            await session.commit()
            return schedule.id

    one_off_id = await another(cron=None, due_at=missed, paused=False)
    paused_id = await another(cron="0 9 * * *", due_at=missed, paused=True)
    future_id = await another(cron="0 9 * * *", due_at=later, paused=False)

    async with session_factory() as session:
        skipped = await skip_missed_runs(session, store, now)
        await session.commit()

    assert skipped == 2
    recurring = await _stored(session_factory, recurring_id)
    assert recurring.next_run_at == _utc(2026, 11, 5, 9, 0)
    assert recurring.last_run_at is None
    assert (await _stored(session_factory, one_off_id)).next_run_at is None
    assert (await _stored(session_factory, paused_id)).next_run_at == missed
    assert (await _stored(session_factory, future_id)).next_run_at == later


async def test_the_loop_reads_the_time_off_the_database_every_pod_shares(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        before = (await session.execute(select(func.now()))).scalar_one()

    read = await _scheduler(session_factory, _Admin())._database_now()

    assert read.tzinfo is not None
    assert read >= before


# ── Limits ───────────────────────────────────────────────────────────────────


def test_a_rule_that_runs_closer_than_the_minimum_is_refused() -> None:
    with pytest.raises(ScheduleError, match="1 minute apart.*once every 5 minutes"):
        require_spacing(
            "* * * * *", LONDON, _utc(2026, 11, 4, 9, 0), timedelta(minutes=5)
        )


def test_a_rule_whose_runs_bunch_once_a_day_is_refused() -> None:
    with pytest.raises(ScheduleError, match="2 minutes apart"):
        require_spacing(
            "0,2 9 * * *", LONDON, _utc(2026, 11, 4, 12, 0), timedelta(minutes=5)
        )


def test_a_rule_spaced_at_the_minimum_is_kept() -> None:
    require_spacing(
        "*/5 * * * *", LONDON, _utc(2026, 11, 4, 9, 0), timedelta(minutes=5)
    )


def test_a_rooms_allowance_refills_at_its_rate() -> None:
    now = [0.0]
    allowance = RoomPostAllowance(burst=2, per_minute=1, clock=lambda: now[0])

    taken = [allowance.take("!room:test") for _ in range(3)]
    other_room = allowance.take("!other:test")
    now[0] = 60.0
    after_a_minute = [allowance.take("!room:test") for _ in range(2)]

    assert taken == [True, True, False]
    assert other_room is True
    assert after_a_minute == [True, False]


async def test_a_run_past_the_rooms_allowance_is_skipped_recorded_and_not_retried(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    due = _utc(2026, 11, 4, 9, 0)
    _, first_id, author_id = await _schedule(session_factory, due_at=due)
    first = await _stored(session_factory, first_id)
    async with session_factory() as session:
        second = await RoomScheduleStore().create(
            session,
            RoomSchedule(
                room_id=first.room_id,
                author_id=author_id,
                agent_ids=list(first.agent_ids),
                text="Post the release notes.",
                cron="0 9 * * *",
                run_at=None,
                timezone=LONDON,
                paused=False,
                next_run_at=due + timedelta(seconds=1),
            ),
        )
        await session.commit()
        second_id = second.id
    admin = _Admin()
    scheduler = _scheduler(session_factory, admin, room_schedule_posts_burst=1)

    await scheduler.fire_due(due + timedelta(seconds=5))
    await scheduler.fire_due(due + timedelta(seconds=15))

    [(_, body, _)] = admin.posts
    assert body == "@triage Summarise the new issues."
    skipped = await _stored(session_factory, second_id)
    assert skipped.last_skipped_at == due + timedelta(seconds=5)
    assert skipped.last_skip_reason is not None
    assert "came faster than Switch sends them (1 at once" in skipped.last_skip_reason
    assert skipped.next_run_at == _utc(2026, 11, 5, 9, 0)
    assert skipped.paused is False
    assert (await _stored(session_factory, first_id)).last_skipped_at is None


async def test_a_workspace_with_a_backlog_does_not_hold_up_another_workspace(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Tenant zero, listed first, has more runs due than one pass fires for
    one workspace; the other workspace's run still goes out in that pass."""
    due = _utc(2026, 11, 4, 9, 0)
    _, first_id, author_id = await _schedule(session_factory, due_at=due)
    first = await _stored(session_factory, first_id)
    async with session_factory() as session:
        for minute in range(1, 5):
            await RoomScheduleStore().create(
                session,
                RoomSchedule(
                    room_id=first.room_id,
                    author_id=author_id,
                    agent_ids=list(first.agent_ids),
                    text=f"Backlog {minute}.",
                    cron="0 9 * * *",
                    run_at=None,
                    timezone=LONDON,
                    paused=False,
                    next_run_at=due + timedelta(seconds=minute),
                ),
            )
        session.add(Tenant(id="tenant-b", slug="tenant-b", name="Tenant B"))
        await session.commit()
    with tenant_scope("tenant-b"):
        other_room, _, _ = await _schedule(
            session_factory, due_at=due, author_email="priya-b@test"
        )
    zero, other = _Admin(), _Admin()
    scheduler = _scheduler(
        session_factory,
        zero,
        others={"tenant-b": other},
        room_schedule_runs_per_workspace_per_pass=2,
    )

    await scheduler.fire_due(due + timedelta(seconds=10))

    assert len(zero.posts) == 2
    assert [(room, body) for room, body, _ in other.posts] == [
        (other_room, "@triage Summarise the new issues.")
    ]

    await scheduler.fire_due(due + timedelta(seconds=20))
    await scheduler.fire_due(due + timedelta(seconds=30))

    assert len(zero.posts) == 5
    assert len(other.posts) == 1

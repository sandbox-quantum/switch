"""Box update deadlines and the critical-update stop."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, CloudMachine, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.box_update_store import update_record
from switch_core.visibility.box_updates import (
    CRITICAL_CUT_IN,
    QUIET_SPELL,
    STOP_NOTICE,
    PendingBox,
    StoredPendingUpdates,
    SweepResult,
    UpdateTarget,
    box_update_pass,
    due,
    stop_for_update,
    sweep_box_updates,
)
from tests.switch_core.hosted_machine_helpers import seed_machine

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)
CRITICAL = UpdateTarget("img@sha256:cr", "critical", T0)


def test_a_low_update_waits_for_the_next_sleep_however_long() -> None:
    target = UpdateTarget("img@sha256:aa", "low", T0)
    assert target.deadline() is None
    assert due(target, T0 + timedelta(days=365), None) == "none"


def test_a_critical_update_tells_the_owner_then_stops_at_the_deadline() -> None:
    target = UpdateTarget("img@sha256:aa", "critical", T0)
    deadline = T0 + timedelta(hours=24)
    notice_from = deadline - STOP_NOTICE
    assert due(target, notice_from - timedelta(seconds=1), None) == "none"
    assert due(target, notice_from, None) == "notify"
    assert due(target, notice_from, notice_from) == "none"
    assert due(target, deadline - timedelta(seconds=1), notice_from) == "none"
    assert due(target, deadline, notice_from) == "stop"


def test_a_critical_box_is_stopped_within_24_hours_even_untold() -> None:
    """The stop is due at the deadline, 24 hours, never later, told or not."""
    target = UpdateTarget("img@sha256:aa", "critical", T0)
    stop_at = next(
        T0 + timedelta(minutes=m)
        for m in range(0, 26 * 60)
        if due(target, T0 + timedelta(minutes=m), None) == "stop"
    )
    assert stop_at - T0 <= timedelta(hours=24)
    assert stop_at - T0 == timedelta(hours=24)


async def _box(session_factory, stop_reason=None, desired="running") -> str:
    async with session_factory() as session:
        user = User(
            name="u",
            email=f"u-{uuid.uuid4().hex[:8]}@example.test",
            role="user",
        )
        session.add(user)
        await session.commit()
        user_id = user.id
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        machine = await seed_machine(
            session,
            owner_id=user_id,
            state="ready",
            desired_state=desired,
            stop_reason=stop_reason,
            revision=1,
            backend="box",
        )
        await session.commit()
        return machine.id


async def _activity(  # type: ignore[no-untyped-def]
    session_factory, machine_id: str, at: datetime, *, running: int, active_at=None
) -> None:
    """The box's controller reports at `at` with `running` sessions; the box
    was last active at `active_at` (an hour before, unless given)."""
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        machine.heartbeat = {
            **(machine.heartbeat or {}),
            "controllers": {"w": {"at": at.isoformat(), "sessions_running": running}},
        }
        machine.active_at = active_at or at - timedelta(hours=1)
        await session.commit()


async def test_the_stop_is_an_ordinary_sleep_a_message_wakes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    deadline = T0 + timedelta(hours=24)
    await _activity(session_factory, machine_id, deadline, running=0)
    async with session_factory() as session:
        assert await stop_for_update(session, machine_id, CRITICAL, deadline)
        await session.commit()
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")
        assert machine.revision == 2


@pytest.mark.parametrize("held", ["paused", "suspended", "admin", "turned_off"])
async def test_the_stop_never_replaces_a_hold(
    session_factory: async_sessionmaker[AsyncSession], held: str
) -> None:
    machine_id = await _box(session_factory, stop_reason=held, desired="stopped")
    async with session_factory() as session:
        assert not await stop_for_update(
            session, machine_id, CRITICAL, T0 + timedelta(hours=25)
        )
        await session.commit()
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine.stop_reason == held


# ── The sweep ────────────────────────────────────────────────────────────────


class _Pending:
    def __init__(self, target, boxes) -> None:  # type: ignore[no-untyped-def]
        self.target, self.boxes = target, boxes

    async def read(self):  # type: ignore[no-untyped-def]
        return self.target, self.boxes


class _Notices:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail = fail

    async def __call__(self, **notice) -> None:  # type: ignore[no-untyped-def]
        self.sent.append(notice)
        if self.fail:
            raise RuntimeError("relay down")


async def _pending_box(session_factory) -> PendingBox:  # type: ignore[no-untyped-def]
    machine_id = await _box(session_factory)
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        return PendingBox(machine_id, machine.owner_id, TENANT_ZERO_ID)


async def test_a_critical_box_is_told_once_then_stopped_at_the_deadline(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    target = UpdateTarget("img@sha256:bb", "critical", T0)
    deadline = T0 + timedelta(hours=24)
    pending, notices = _Pending(target, [box]), _Notices()

    early = await sweep_box_updates(session_factory, pending, notices, T0)
    assert early == SweepResult()
    told = await sweep_box_updates(
        session_factory, pending, notices, deadline - STOP_NOTICE
    )
    assert told.notified == [box.machine_id] and told.stopped == []
    again = await sweep_box_updates(
        session_factory, pending, notices, deadline - timedelta(minutes=1)
    )
    assert again == SweepResult()
    assert notices.sent == [
        {
            "owner_id": box.owner_id,
            "tenant_id": TENANT_ZERO_ID,
            "severity": "critical",
            "stop_at": deadline,
        }
    ]
    await _activity(session_factory, box.machine_id, deadline, running=0)
    stopped = await sweep_box_updates(session_factory, pending, notices, deadline)
    assert stopped.stopped == [box.machine_id] and stopped.notified == []
    async with session_factory() as session:
        machine = await session.get(CloudMachine, box.machine_id)
        assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")
    assert len(notices.sent) == 1


async def test_a_box_never_told_is_told_and_stopped_in_the_same_pass(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Core down through the notice hour: at the deadline the owner is told,
    then the box stopped, in one pass, never later."""
    box = await _pending_box(session_factory)
    target = UpdateTarget("img@sha256:bb", "critical", T0)
    notices = _Notices()
    await _activity(
        session_factory, box.machine_id, T0 + timedelta(hours=24), running=0
    )
    result = await sweep_box_updates(
        session_factory, _Pending(target, [box]), notices, T0 + timedelta(hours=24)
    )
    assert result.notified == [box.machine_id] == result.stopped
    assert len(notices.sent) == 1


async def test_a_failed_notice_is_never_retried_and_never_holds_the_stop(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    target = UpdateTarget("img@sha256:bb", "critical", T0)
    pending, notices = _Pending(target, [box]), _Notices(fail=True)
    deadline = T0 + timedelta(hours=24)
    await sweep_box_updates(session_factory, pending, notices, deadline - STOP_NOTICE)
    await sweep_box_updates(
        session_factory, pending, notices, deadline - timedelta(minutes=5)
    )
    await _activity(session_factory, box.machine_id, deadline, running=0)
    result = await sweep_box_updates(session_factory, pending, notices, deadline)
    assert len(notices.sent) == 1
    assert result.stopped == [box.machine_id]


async def test_a_new_image_gets_its_own_notice(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Told once per box and image: a later critical update tells again."""
    box = await _pending_box(session_factory)
    notices = _Notices()
    first = UpdateTarget("img@sha256:one", "critical", T0)
    second = UpdateTarget("img@sha256:two", "critical", T0 + timedelta(hours=2))
    await sweep_box_updates(
        session_factory, _Pending(first, [box]), notices, T0 + timedelta(hours=23)
    )
    await sweep_box_updates(
        session_factory, _Pending(second, [box]), notices, T0 + timedelta(hours=25)
    )
    assert len(notices.sent) == 2


async def test_no_target_does_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notices = _Notices()
    result = await sweep_box_updates(session_factory, _Pending(None, []), notices, T0)
    assert result == SweepResult() and notices.sent == []


# ── The boxes behind, from the scaler's reported digest ─────────────────────

TARGET_DIGEST = "sha256:" + "b" * 64
OLD_DIGEST = "sha256:" + "a" * 64


async def _report(session_factory, machine_id: str, digest: str | None) -> None:  # type: ignore[no-untyped-def]
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        machine.heartbeat = {"box": {"image": digest}} if digest else None
        await session.commit()


async def test_only_awake_boxes_reported_on_another_digest_are_behind(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    behind, current, unknown = (
        await _box(session_factory),
        await _box(session_factory),
        await _box(session_factory),
    )
    asleep = await _box(session_factory, stop_reason="idle", desired="stopped")
    await _report(session_factory, behind, OLD_DIGEST)
    await _report(session_factory, current, TARGET_DIGEST)
    await _report(session_factory, unknown, None)
    await _report(session_factory, asleep, OLD_DIGEST)
    target = UpdateTarget(f"registry.example/box@{TARGET_DIGEST}", "critical", T0)

    found, boxes = await StoredPendingUpdates(session_factory, target).read()

    assert found == target
    mine = {b.machine_id: b for b in boxes}
    assert behind in mine
    assert not {current, unknown, asleep} & set(mine)
    assert mine[behind].tenant_id == TENANT_ZERO_ID


async def test_no_configured_update_reads_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    assert await StoredPendingUpdates(session_factory, None).read() == (None, [])


def test_the_target_comes_from_the_setting() -> None:
    from switch_core.config import HostedBoxUpdate

    update = HostedBoxUpdate(
        image=f"registry.example/box@{TARGET_DIGEST}",
        severity="high",
        published_at=T0,
    )
    assert UpdateTarget.from_config(update) == UpdateTarget(update.image, "high", T0)
    assert UpdateTarget.from_config(None) is None
    with pytest.raises(ValueError):
        HostedBoxUpdate(
            image="registry.example/box:latest", severity="high", published_at=T0
        )


async def test_the_pass_runs_against_the_reported_digests(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    await _report(session_factory, machine_id, OLD_DIGEST)
    target = UpdateTarget(f"registry.example/box@{TARGET_DIGEST}", "critical", T0)
    notices = _Notices()
    await _activity(session_factory, machine_id, T0 + timedelta(hours=24), running=0)
    run = box_update_pass(session_factory, target, notices)
    result = await run(T0 + timedelta(hours=24))
    assert machine_id in result.stopped
    assert (
        len([n for n in notices.sent if n["stop_at"] == T0 + timedelta(hours=24)]) >= 1
    )


async def test_two_sweeps_at_once_send_one_notice(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Notify once holds across processes: the record's row is the claim."""
    box = await _pending_box(session_factory)
    target = UpdateTarget("img@sha256:cc", "critical", T0)
    pending, notices = _Pending(target, [box]), _Notices()
    at = T0 + timedelta(hours=24) - STOP_NOTICE
    results = await asyncio.gather(
        sweep_box_updates(session_factory, pending, notices, at),
        sweep_box_updates(session_factory, pending, notices, at),
    )
    assert sum(len(r.notified) for r in results) == 1
    assert len(notices.sent) == 1


async def test_the_record_holds_when_the_owner_was_told_and_the_box_stopped(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    target = UpdateTarget("img@sha256:dd", "critical", T0)
    deadline = T0 + timedelta(hours=24)
    pending = _Pending(target, [box])
    await sweep_box_updates(
        session_factory, pending, _Notices(), deadline - STOP_NOTICE
    )
    async with session_factory() as session:
        record = await update_record(session, box.machine_id, target.image)
    assert record is not None
    assert (record.severity, record.stop_at, record.stopped_at) == (
        "critical",
        deadline,
        None,
    )
    await _activity(session_factory, box.machine_id, deadline, running=0)
    await sweep_box_updates(session_factory, pending, _Notices(), deadline)
    async with session_factory() as session:
        record = await update_record(session, box.machine_id, target.image)
    assert record is not None and record.stopped_at is not None


@pytest.mark.parametrize(
    ("severity", "window"),
    [("high", timedelta(hours=72)), ("medium", timedelta(days=14))],
)
def test_high_and_medium_tell_the_owner_then_stop_at_the_deadline(
    severity, window
) -> None:
    target = UpdateTarget("img@sha256:aa", severity, T0)
    deadline = T0 + window
    assert due(target, deadline - STOP_NOTICE - timedelta(seconds=1), None) == "none"
    assert due(target, deadline - STOP_NOTICE, None) == "notify"
    assert (
        due(target, deadline - timedelta(seconds=1), deadline - STOP_NOTICE) == "none"
    )
    assert due(target, deadline, deadline - STOP_NOTICE) == "stop"


@pytest.mark.parametrize(
    ("severity", "window"),
    [("high", timedelta(hours=72)), ("medium", timedelta(days=14))],
)
async def test_high_and_medium_wait_for_a_quiet_spell_never_a_running_turn(
    session_factory: async_sessionmaker[AsyncSession],
    severity: str,
    window: timedelta,
) -> None:
    """Told an hour before; from the deadline, a running turn holds the stop,
    and so does a turn ended less than `QUIET_SPELL` ago; then it sleeps."""
    box = await _pending_box(session_factory)
    target = UpdateTarget(f"img@sha256:{severity}", severity, T0)  # type: ignore[arg-type]
    deadline = T0 + window
    pending, notices = _Pending(target, [box]), _Notices()
    told = await sweep_box_updates(
        session_factory, pending, notices, deadline - STOP_NOTICE
    )
    assert told.notified == [box.machine_id]

    later = deadline + timedelta(hours=3)
    await _activity(session_factory, box.machine_id, later, running=1, active_at=later)
    busy = await sweep_box_updates(session_factory, pending, notices, later)
    assert busy.waiting == [box.machine_id] and busy.stopped == []

    ended = later + timedelta(minutes=1)
    await _activity(session_factory, box.machine_id, ended, running=0, active_at=ended)
    soon = ended + QUIET_SPELL - timedelta(seconds=1)
    await _activity(session_factory, box.machine_id, soon, running=0, active_at=ended)
    assert (await sweep_box_updates(session_factory, pending, notices, soon)).waiting

    quiet = ended + QUIET_SPELL
    await _activity(session_factory, box.machine_id, quiet, running=0, active_at=ended)
    stopped = await sweep_box_updates(session_factory, pending, notices, quiet)
    assert stopped.stopped == [box.machine_id]
    assert [n["severity"] for n in notices.sent] == [severity]
    async with session_factory() as session:
        machine = await session.get(CloudMachine, box.machine_id)
        assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")


async def test_critical_waits_for_the_turn_then_cuts_in_at_15_minutes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    deadline = T0 + timedelta(hours=24)
    pending, notices = _Pending(CRITICAL, [box]), _Notices()
    await sweep_box_updates(session_factory, pending, notices, deadline - STOP_NOTICE)

    for minute in (0, 14):
        at = deadline + timedelta(minutes=minute)
        await _activity(session_factory, box.machine_id, at, running=1, active_at=at)
        held = await sweep_box_updates(session_factory, pending, notices, at)
        assert held.waiting == [box.machine_id] and held.stopped == []

    cut = deadline + CRITICAL_CUT_IN
    await _activity(session_factory, box.machine_id, cut, running=1, active_at=cut)
    stopped = await sweep_box_updates(session_factory, pending, notices, cut)
    assert stopped.stopped == [box.machine_id]


async def test_critical_stops_as_soon_as_the_turn_ends(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """No quiet spell for critical: the first pass with no session running."""
    box = await _pending_box(session_factory)
    deadline = T0 + timedelta(hours=24)
    pending = _Pending(CRITICAL, [box])
    at = deadline + timedelta(minutes=2)
    await _activity(session_factory, box.machine_id, at, running=0, active_at=at)
    stopped = await sweep_box_updates(session_factory, pending, _Notices(), at)
    assert stopped.stopped == [box.machine_id]


async def test_a_low_update_never_tells_or_stops(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    notices = _Notices()
    target = UpdateTarget("img@sha256:low", "low", T0)
    result = await sweep_box_updates(
        session_factory, _Pending(target, [box]), notices, T0 + timedelta(days=365)
    )
    assert result == SweepResult() and notices.sent == []

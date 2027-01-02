"""Getting boxes onto a new image: stopped while quiet or at the deadline, then woken."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentSessionActivityItem,
    CloudMachine,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.box_update_store import update_record
from switch_core.db.stores.hosted_pool_store import record_operator
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import box_namespace_for
from switch_core.visibility.box_updates import (
    CUT_IN,
    MOVABLE_GRACE,
    STOP_NOTICE,
    TURN_QUIET,
    Pending,
    PendingBox,
    StoredPendingUpdates,
    SweepResult,
    TurnActivity,
    UpdateTarget,
    box_update_pass,
    digest_of,
    due,
    may_stop,
    quiet,
    stop_for_update,
    sweep_box_updates,
    turn_activity,
)
from switch_core.visibility.keyed_id import KeyedIdKey
from tests.switch_core.hosted_machine_helpers import (
    link_controller,
    place_managed_agent,
    seed_machine,
)

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)
TARGET_DIGEST = "sha256:" + "b" * 64
OLD_DIGEST = "sha256:" + "a" * 64
TARGET_IMAGE = f"registry.example/box@{TARGET_DIGEST}"
IDLE = TurnActivity(running=False, last_at=None)
BUSY = TurnActivity(running=True, last_at=None)


def _target(severity: str = "low", published_at: datetime = T0) -> UpdateTarget:
    return UpdateTarget(TARGET_IMAGE, severity, published_at)  # type: ignore[arg-type]


# ── The rules ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("severity", "window"),
    [
        ("critical", timedelta(0)),
        ("high", timedelta(hours=4)),
        ("low", timedelta(days=2)),
    ],
)
def test_each_urgency_has_its_deadline(severity: str, window: timedelta) -> None:
    target = _target(severity)
    assert target.deadline() == T0 + window
    assert due(target, T0 + window - timedelta(seconds=1), T0) == "none"
    assert due(target, T0 + window, T0) == "stop"


@pytest.mark.parametrize(
    ("severity", "window"), [("high", timedelta(hours=4)), ("low", timedelta(days=2))]
)
def test_high_and_low_tell_the_owner_an_hour_before(
    severity: str, window: timedelta
) -> None:
    target = _target(severity)
    deadline = T0 + window
    assert due(target, deadline - STOP_NOTICE - timedelta(seconds=1), None) == "none"
    assert due(target, deadline - STOP_NOTICE, None) == "notify"
    assert due(target, deadline - STOP_NOTICE, deadline - STOP_NOTICE) == "none"


def test_critical_gives_no_notice_hour_but_tells_the_owner_at_once() -> None:
    target = _target("critical")
    assert not target.tells_owners()  # no hour's notice
    assert due(target, T0, None) == "notify"
    assert due(target, T0, T0) == "stop"


def test_past_the_deadline_a_turn_holds_the_stop_until_the_cut_in() -> None:
    target = _target("high")
    deadline = target.deadline()
    told = deadline - STOP_NOTICE
    assert not may_stop(target, IDLE, deadline - timedelta(seconds=1), told)
    assert may_stop(target, IDLE, deadline, told)
    assert not may_stop(target, BUSY, deadline + CUT_IN - timedelta(seconds=1), told)
    assert may_stop(target, BUSY, deadline + CUT_IN, told)


def test_a_short_digest_matches_the_full_one() -> None:
    short = UpdateTarget("sha256:" + "b" * 12, "low", T0)
    assert short.runs(TARGET_DIGEST)
    assert not short.runs(OLD_DIGEST)
    assert _target().runs(TARGET_DIGEST)


def _machine(at: datetime, started: datetime | None) -> CloudMachine:
    report: dict = {"at": at.isoformat(), "sessions_running": 2}
    if started is not None:
        report["started_at"] = started.isoformat()
    return CloudMachine(heartbeat={"controllers": {"w": report}})


def test_quiet_is_five_minutes_with_no_turn_open_sessions_or_not() -> None:
    now = T0 + timedelta(hours=1)
    up = _machine(now, T0)
    assert quiet(up, TurnActivity(False, now - TURN_QUIET), now)
    assert not quiet(
        up, TurnActivity(False, now - TURN_QUIET + timedelta(seconds=1)), now
    )
    assert not quiet(up, TurnActivity(True, now - timedelta(hours=1)), now)
    assert quiet(up, IDLE, now)


def test_a_box_just_woken_is_not_quiet_yet() -> None:
    now = T0 + timedelta(hours=1)
    assert not quiet(_machine(now, now - timedelta(minutes=2)), IDLE, now)
    assert quiet(_machine(now, now - TURN_QUIET), IDLE, now)


def test_a_box_not_reporting_or_not_saying_when_it_started_is_not_quiet() -> None:
    now = T0 + timedelta(hours=1)
    assert not quiet(_machine(now - timedelta(minutes=6), T0), IDLE, now)
    assert not quiet(_machine(now, None), IDLE, now)
    assert not quiet(CloudMachine(heartbeat=None), IDLE, now)


# ── The machine ──────────────────────────────────────────────────────────────


async def _box(session_factory, stop_reason=None, desired="running") -> str:  # type: ignore[no-untyped-def]
    async with session_factory() as session:
        user = User(
            name="u", email=f"u-{uuid.uuid4().hex[:8]}@example.test", role="user"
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


async def _state(session_factory, machine_id: str) -> tuple[str, str | None]:  # type: ignore[no-untyped-def]
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        return machine.desired_state, machine.stop_reason


async def _reports(  # type: ignore[no-untyped-def]
    session_factory, machine_id: str, at: datetime, *, image: str = OLD_DIGEST
) -> None:
    """The box's controller reports at `at`, up an hour, and the scaler
    reports it on `image`."""
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        machine.heartbeat = {
            "box": {"image": image},
            "controllers": {
                "w": {
                    "at": at.isoformat(),
                    "sessions_running": 1,
                    "started_at": (at - timedelta(hours=1)).isoformat(),
                }
            },
        }
        await session.commit()


async def _yes(_machine: CloudMachine) -> bool:
    return True


async def test_the_stop_is_an_ordinary_sleep_a_message_wakes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    async with session_factory() as session:
        assert await stop_for_update(session, machine_id, _yes, T0)
        await session.commit()
    assert await _state(session_factory, machine_id) == ("stopped", "idle")


@pytest.mark.parametrize("held", ["paused", "suspended", "admin", "turned_off"])
async def test_the_stop_never_replaces_a_hold(
    session_factory: async_sessionmaker[AsyncSession], held: str
) -> None:
    machine_id = await _box(session_factory, stop_reason=held, desired="stopped")
    async with session_factory() as session:
        assert not await stop_for_update(session, machine_id, _yes, T0)
        await session.commit()
    assert await _state(session_factory, machine_id) == ("stopped", held)


# ── The sweep ────────────────────────────────────────────────────────────────


class _Pending:
    """The pass's read, and the fresh one just before each stop: `held_now`
    turns the hold on between the two."""

    def __init__(self, target, boxes, held: bool = False) -> None:  # type: ignore[no-untyped-def]
        self.target, self.boxes, self.held = target, boxes, held
        self.held_now = held

    async def read(self, now: datetime) -> Pending:
        return Pending(self.target, self.boxes, self.held)

    async def still_pending(
        self, machine: CloudMachine, target: UpdateTarget, now: datetime
    ) -> bool:
        running = ((machine.heartbeat or {}).get("box") or {}).get("image")
        return (
            not self.held_now and isinstance(running, str) and not target.runs(running)
        )


class _Turns:
    def __init__(self, activity: TurnActivity = IDLE) -> None:
        self.activity = activity

    async def __call__(
        self, machine_ids: Mapping[str, Any], now: datetime
    ) -> dict[str, TurnActivity]:
        return dict.fromkeys(machine_ids, self.activity)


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


async def test_a_quiet_box_is_stopped_then_woken_on_the_new_image(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    pending, turns, notices = _Pending(_target(), [box]), _Turns(), _Notices()
    at = T0 + timedelta(minutes=10)
    await _reports(session_factory, box.machine_id, at)

    stopped = await sweep_box_updates(session_factory, pending, turns, notices, at)
    assert stopped.stopped == [box.machine_id] and notices.sent == []
    assert await _state(session_factory, box.machine_id) == ("stopped", "idle")

    # Asleep, not moved yet: left asleep.
    pending.boxes = []
    later = at + timedelta(minutes=1)
    assert (
        await sweep_box_updates(session_factory, pending, turns, notices, later)
    ).woken == []
    assert await _state(session_factory, box.machine_id) == ("stopped", "idle")

    # The operator moved it: woken, once.
    await _reports(session_factory, box.machine_id, later, image=TARGET_DIGEST)
    woken = await sweep_box_updates(session_factory, pending, turns, notices, later)
    assert woken.woken == [box.machine_id]
    assert await _state(session_factory, box.machine_id) == ("running", None)
    again = await sweep_box_updates(session_factory, pending, turns, notices, later)
    assert again.woken == []
    async with session_factory() as session:
        record = await update_record(session, box.machine_id, TARGET_IMAGE)
    assert record is not None and record.woken_at == later


async def test_a_box_busy_or_recently_busy_is_left_awake(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    at = T0 + timedelta(minutes=10)
    await _reports(session_factory, box.machine_id, at)
    for activity in (BUSY, TurnActivity(False, at - timedelta(minutes=2))):
        result = await sweep_box_updates(
            session_factory,
            _Pending(_target(), [box]),
            _Turns(activity),
            _Notices(),
            at,
        )
        assert result.waiting == [box.machine_id] and result.stopped == []
    assert await _state(session_factory, box.machine_id) == ("running", None)


async def test_a_box_a_message_woke_first_is_left_awake_then_stopped_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    pending, turns = _Pending(_target(), [box]), _Turns()
    at = T0 + timedelta(minutes=10)
    await _reports(session_factory, box.machine_id, at)
    await sweep_box_updates(session_factory, pending, turns, _Notices(), at)
    # A message wakes it before it was moved.
    async with session_factory() as session:
        machine = await session.get(CloudMachine, box.machine_id)
        machine.desired_state, machine.stop_reason = "running", None
        await session.commit()
    pending.boxes = []
    result = await sweep_box_updates(session_factory, pending, turns, _Notices(), at)
    assert result.woken == []
    async with session_factory() as session:
        record = await update_record(session, box.machine_id, TARGET_IMAGE)
    assert record is not None and record.woken_at is not None
    # Still on the old image, quiet again: stopped again, its wake owed again.
    pending.boxes = [box]
    later = at + timedelta(hours=1)
    await _reports(session_factory, box.machine_id, later)
    assert (
        await sweep_box_updates(session_factory, pending, turns, _Notices(), later)
    ).stopped
    async with session_factory() as session:
        record = await update_record(session, box.machine_id, TARGET_IMAGE)
    assert record is not None and (record.stopped_at, record.woken_at) == (later, None)


async def test_nothing_is_stopped_while_the_operator_holds_the_rollout(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    at = T0 + timedelta(days=3)
    await _reports(session_factory, box.machine_id, at)
    result = await sweep_box_updates(
        session_factory, _Pending(_target(), [box], held=True), _Turns(), _Notices(), at
    )
    assert result == SweepResult()
    assert await _state(session_factory, box.machine_id) == ("running", None)


async def test_critical_stops_a_busy_box_once_its_turn_ends_or_at_the_cut_in(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    pending, notices = _Pending(_target("critical"), [box]), _Notices()
    await _reports(session_factory, box.machine_id, T0)
    told = await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, T0)
    # No email for critical (as on main), but the moment it's first due is kept.
    assert told.notified == [] and told.waiting == [box.machine_id]
    held = await sweep_box_updates(
        session_factory,
        pending,
        _Turns(BUSY),
        notices,
        T0 + CUT_IN - timedelta(seconds=1),
    )
    assert held.waiting == [box.machine_id]
    cut = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, T0 + CUT_IN
    )
    assert cut.stopped == [box.machine_id]
    assert notices.sent == []


async def test_critical_stops_a_box_just_woken_as_soon_as_no_turn_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """No quiet spell for critical: up a minute, no turn, stopped."""
    box = await _pending_box(session_factory)
    async with session_factory() as session:
        machine = await session.get(CloudMachine, box.machine_id)
        machine.heartbeat = {
            "box": {"image": OLD_DIGEST},
            "controllers": {"w": {"at": T0.isoformat(), "started_at": T0.isoformat()}},
        }
        await session.commit()
    result = await sweep_box_updates(
        session_factory, _Pending(_target("critical"), [box]), _Turns(), _Notices(), T0
    )
    assert result.stopped == [box.machine_id]


async def test_high_tells_the_owner_once_then_forces_the_stop_at_the_deadline(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    target = _target("high")
    deadline = target.deadline()
    pending, busy, notices = _Pending(target, [box]), _Turns(BUSY), _Notices()
    await _reports(session_factory, box.machine_id, deadline)

    told = await sweep_box_updates(
        session_factory, pending, busy, notices, deadline - STOP_NOTICE
    )
    assert told.notified == [box.machine_id] and told.stopped == []
    again = await sweep_box_updates(
        session_factory, pending, busy, notices, deadline - timedelta(minutes=1)
    )
    assert again.notified == []
    assert notices.sent == [
        {
            "owner_id": box.owner_id,
            "tenant_id": TENANT_ZERO_ID,
            "severity": "high",
            "stop_at": deadline,
        }
    ]
    # Past the deadline, the turn running a moment ago has ended: stopped.
    ended = TurnActivity(False, deadline - timedelta(seconds=30))
    stopped = await sweep_box_updates(
        session_factory, pending, _Turns(ended), notices, deadline
    )
    assert stopped.stopped == [box.machine_id]
    assert len(notices.sent) == 1


async def test_a_box_never_told_is_told_at_the_deadline_and_stopped_an_hour_later(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Past its deadline and never told (it was asleep at the notice): told
    now, of a stop an hour away, and not cut off in the same pass."""
    box = await _pending_box(session_factory)
    target = _target("high")
    at = target.deadline() + CUT_IN
    await _reports(session_factory, box.machine_id, at)
    notices = _Notices()
    pending = _Pending(target, [box])
    result = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, at
    )
    assert result.notified == [box.machine_id] and result.stopped == []
    assert notices.sent[0]["stop_at"] == at + STOP_NOTICE
    later = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, at + STOP_NOTICE + CUT_IN
    )
    assert later.stopped == [box.machine_id]
    assert len(notices.sent) == 1


async def test_a_box_stopped_while_quiet_is_still_told_when_due(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A row a quiet stop left takes the notice later, if the box is awake
    behind again by then."""
    box = await _pending_box(session_factory)
    target = _target("high")
    await _reports(session_factory, box.machine_id, T0 + timedelta(minutes=10))
    await sweep_box_updates(
        session_factory,
        _Pending(target, [box]),
        _Turns(),
        _Notices(),
        T0 + timedelta(minutes=10),
    )
    async with session_factory() as session:
        machine = await session.get(CloudMachine, box.machine_id)
        machine.desired_state, machine.stop_reason = "running", None
        await session.commit()
    notices = _Notices()
    at = target.deadline() - STOP_NOTICE
    await _reports(session_factory, box.machine_id, at)
    result = await sweep_box_updates(
        session_factory, _Pending(target, [box]), _Turns(BUSY), notices, at
    )
    assert result.notified == [box.machine_id] and len(notices.sent) == 1


async def test_a_failed_notice_is_never_retried_and_never_holds_the_stop(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    target = _target("high")
    deadline = target.deadline()
    pending, busy, notices = _Pending(target, [box]), _Turns(BUSY), _Notices(fail=True)
    await _reports(session_factory, box.machine_id, deadline)
    await sweep_box_updates(
        session_factory, pending, busy, notices, deadline - STOP_NOTICE
    )
    await sweep_box_updates(
        session_factory, pending, busy, notices, deadline - timedelta(minutes=5)
    )
    result = await sweep_box_updates(
        session_factory, pending, _Turns(), notices, deadline
    )
    assert len(notices.sent) == 1
    assert result.stopped == [box.machine_id]


async def test_two_sweeps_at_once_send_one_notice(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    target = _target("high")
    pending, busy, notices = _Pending(target, [box]), _Turns(BUSY), _Notices()
    at = target.deadline() - STOP_NOTICE
    await _reports(session_factory, box.machine_id, at)
    results = await asyncio.gather(
        sweep_box_updates(session_factory, pending, busy, notices, at),
        sweep_box_updates(session_factory, pending, busy, notices, at),
    )
    assert sum(len(r.notified) for r in results) == 1
    assert len(notices.sent) == 1


async def test_no_target_does_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notices = _Notices()
    result = await sweep_box_updates(
        session_factory, _Pending(None, []), _Turns(), notices, T0
    )
    assert result == SweepResult() and notices.sent == []


# ── The boxes behind, and the target ────────────────────────────────────────


async def _report(session_factory, machine_id: str, digest: str | None) -> None:  # type: ignore[no-untyped-def]
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        machine.heartbeat = {"box": {"image": digest}} if digest else None
        await session.commit()


async def _operator(
    session_factory, at: datetime, short: str | None, blocked=(), movable=None
) -> None:  # type: ignore[no-untyped-def]
    async with session_factory() as session:
        await record_operator(
            session,
            template_revision=None,
            capabilities=[],
            now=at,
            rollout=None
            if short is None
            else {
                "image": short,
                "stage": "rest",
                "boxes": {},
                "blocked": list(blocked),
                **({} if movable is None else {"movable": sorted(movable)}),
            },
        )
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
    target = _target("high")

    found = await StoredPendingUpdates(session_factory, target).read(T0)

    assert found.target == target
    mine = {b.machine_id: b for b in found.boxes}
    assert behind in mine
    assert not {current, unknown, asleep} & set(mine)
    assert mine[behind].tenant_id == TENANT_ZERO_ID


async def test_without_a_setting_the_operators_target_is_low_from_when_it_was_first_reported(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    await _report(session_factory, machine_id, OLD_DIGEST)
    await _operator(session_factory, T0, "b" * 12)
    await _operator(session_factory, T0 + timedelta(minutes=3), "b" * 12)

    found = await StoredPendingUpdates(session_factory, None).read(
        T0 + timedelta(minutes=4)
    )

    assert found.target == UpdateTarget("sha256:" + "b" * 12, "low", T0)
    assert machine_id in {b.machine_id for b in found.boxes}
    assert not found.held


async def test_a_new_operator_target_restarts_the_clock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _operator(session_factory, T0, "a" * 12)
    await _operator(session_factory, T0 + timedelta(hours=1), "b" * 12)
    found = await StoredPendingUpdates(session_factory, None).read(
        T0 + timedelta(hours=1)
    )
    assert found.target is not None
    assert found.target.published_at == T0 + timedelta(hours=1)


@pytest.mark.parametrize("urgency", ["low", "high", "critical"])
async def test_a_quiet_box_is_stopped_at_the_urgency_the_operator_gives_its_own_target(
    session_factory: async_sessionmaker[AsyncSession], urgency: str
) -> None:
    """Found by QA: with no `HOSTED_BOX_UPDATE`, the operator's target reads
    as `low` and the sweep raises it to the operator's urgency from the kept
    history. The fresh check before each stop compared the whole target, the
    urgency too, so no box was ever stopped for a high or critical update
    the operator named. It compares the image."""
    from switch_core.db.stores.box_update_store import record_target

    machine_id = await _box(session_factory)
    at = T0 + timedelta(minutes=10)
    await _reports(session_factory, machine_id, at)
    short = "b" * 12
    await _operator(session_factory, T0, short)
    await _operator(session_factory, at, short)
    async with session_factory() as session:
        await record_target(
            session,
            image=f"sha256:{short}",
            severity=urgency,
            published_at=T0,
            source="operator",
            now=T0,
        )
        await session.commit()

    result = await sweep_box_updates(
        session_factory,
        StoredPendingUpdates(session_factory, None),
        _Turns(),
        _Notices(),
        at,
    )

    assert result.stopped == [machine_id], urgency
    assert await _state(session_factory, machine_id) == ("stopped", "idle")


async def test_an_operator_that_stopped_reporting_or_holds_the_rollout(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _operator(session_factory, T0, "b" * 12, blocked=["paused"])
    held = await StoredPendingUpdates(session_factory, None).read(T0)
    assert held.held
    silent = await StoredPendingUpdates(session_factory, None).read(
        T0 + timedelta(hours=1)
    )
    assert silent == Pending(None, [], False)


async def test_the_setting_applies_to_its_own_image_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    setting = _target("critical")
    await _operator(session_factory, T0, "b" * 12)
    assert (
        await StoredPendingUpdates(session_factory, setting).read(T0)
    ).target == setting
    # The operator has moved on to another image: the setting no longer applies.
    await _operator(session_factory, T0 + timedelta(hours=1), "c" * 12)
    moved_on = await StoredPendingUpdates(session_factory, setting).read(
        T0 + timedelta(hours=1)
    )
    assert moved_on.target is not None and moved_on.target.severity == "low"
    # No operator reporting: the setting stands on its own.
    alone = await StoredPendingUpdates(session_factory, setting).read(
        T0 + timedelta(days=1)
    )
    assert alone.target == setting


def test_the_target_comes_from_the_setting() -> None:
    from switch_core.config import HostedBoxUpdate

    update = HostedBoxUpdate(image=TARGET_IMAGE, urgency="critical", published_at=T0)
    assert UpdateTarget.from_config(update) == UpdateTarget(
        TARGET_IMAGE, "critical", T0
    )
    assert UpdateTarget.from_config(None) is None


async def test_the_pass_runs_against_the_reported_digests(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    target = _target("critical")
    await _reports(session_factory, machine_id, T0)
    run = box_update_pass(session_factory, target, _Notices())
    result = await run(T0)
    assert machine_id in result.stopped


# ── Turns on a box ───────────────────────────────────────────────────────────


async def _agent_on_box(session_factory) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    machine_id = await _box(session_factory)
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        machine = await session.get(CloudMachine, machine_id)
        controller = await link_controller(session, machine)
        definition = await place_managed_agent(
            session,
            owner_id=machine.owner_id,
            controller_id=controller.id,
            name=f"agent-{uuid.uuid4().hex[:6]}",
        )
        await session.commit()
        return machine_id, definition.agent_id


async def _turn(
    session_factory, agent_id: str, turn_id: str, status: str, at: datetime
) -> None:  # type: ignore[no-untyped-def]
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=agent_id,
                session_id="s1",
                turn_id=turn_id,
                item_id="turn",
                kind="turn",
                revision=1,
                status=status,
                title="",
                text="",
                occurred_at=at,
                updated_at=at,
            )
        )
        await session.commit()


async def test_turn_activity_reads_the_boxs_agents_turns(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id, agent_id = await _agent_on_box(session_factory)
    assert await turn_activity(session_factory, machine_id, T0) == IDLE

    await _turn(session_factory, agent_id, "t1", "completed", T0 - timedelta(minutes=8))
    assert await turn_activity(session_factory, machine_id, T0) == TurnActivity(
        False, T0 - timedelta(minutes=8)
    )

    await _turn(session_factory, agent_id, "t2", "running", T0 - timedelta(minutes=1))
    assert await turn_activity(session_factory, machine_id, T0) == TurnActivity(
        True, T0 - timedelta(minutes=1)
    )


async def test_a_turn_left_running_by_a_dead_host_does_not_hold_the_box(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id, agent_id = await _agent_on_box(session_factory)
    await _turn(session_factory, agent_id, "t1", "running", T0 - timedelta(hours=1))
    assert await turn_activity(session_factory, machine_id, T0) == TurnActivity(
        False, T0 - timedelta(hours=1)
    )


# ── only the boxes the operator would move now are put to sleep ──

MOVABLE_KEY = KeyedIdKey(b"m" * 32, "k1")


def _namespace(machine_id: str) -> str:
    return box_namespace_for(box_keyed_id_at(MOVABLE_KEY, machine_id, 0))


async def test_a_box_waiting_its_turn_is_not_put_to_sleep(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The operator is still on its canary: only the canary is stopped for the
    update, so the box waiting behind it isn't stopped and woken again on its
    old image at every quiet spell (matrix F2 and C1)."""
    canary, waiting = await _box(session_factory), await _box(session_factory)
    await _report(session_factory, canary, OLD_DIGEST)
    await _report(session_factory, waiting, OLD_DIGEST)
    await _operator(session_factory, T0, "b" * 12, movable=[_namespace(canary)])

    found = await StoredPendingUpdates(session_factory, None, MOVABLE_KEY).read(T0)

    behind = {b.machine_id for b in found.boxes}
    assert canary in behind
    assert waiting not in behind


async def test_once_the_operator_moves_on_every_box_behind_is_put_to_sleep(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    first, second = await _box(session_factory), await _box(session_factory)
    await _report(session_factory, first, OLD_DIGEST)
    await _report(session_factory, second, OLD_DIGEST)
    await _operator(
        session_factory, T0, "b" * 12, movable=[_namespace(first), _namespace(second)]
    )

    found = await StoredPendingUpdates(session_factory, None, MOVABLE_KEY).read(T0)

    assert {first, second} <= {b.machine_id for b in found.boxes}


async def test_an_operator_that_doesn_t_say_has_every_box_behind_put_to_sleep(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An older operator sends no `movable`, and without a key Core can't match
    one: both keep today's behaviour."""
    machine_id = await _box(session_factory)
    await _report(session_factory, machine_id, OLD_DIGEST)
    await _operator(session_factory, T0, "b" * 12)
    unsaid = await StoredPendingUpdates(session_factory, None, MOVABLE_KEY).read(T0)
    assert machine_id in {b.machine_id for b in unsaid.boxes}

    await _operator(session_factory, T0, "b" * 12, movable=[])
    no_key = await StoredPendingUpdates(session_factory, None).read(T0)
    assert machine_id in {b.machine_id for b in no_key.boxes}


# ── a box stopped for an update another replaced is still woken ──

NEWER_DIGEST = "sha256:" + "c" * 64
NEWER_IMAGE = f"registry.example/box@{NEWER_DIGEST}"


async def test_a_box_stopped_for_a_replaced_target_is_woken_on_either_image(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Stopped for B, then C was published before the operator moved it:
    it's woken once it runs C (or B, which it was stopped for), not left
    asleep until a message wakes it. Not moved yet: left asleep."""
    boxes = [await _pending_box(session_factory) for _ in range(3)]
    at = T0 + timedelta(minutes=10)
    for box in boxes:
        await _reports(session_factory, box.machine_id, at)
    stopped = await sweep_box_updates(
        session_factory, _Pending(_target(), boxes), _Turns(), _Notices(), at
    )
    assert sorted(stopped.stopped) == sorted(b.machine_id for b in boxes)
    later = at + timedelta(hours=1)
    on_newer, on_replaced, not_moved = boxes
    await _reports(session_factory, on_newer.machine_id, later, image=NEWER_DIGEST)
    await _reports(session_factory, on_replaced.machine_id, later, image=TARGET_DIGEST)
    newer = UpdateTarget(NEWER_IMAGE, "low", later)
    woken = await sweep_box_updates(
        session_factory, _Pending(newer, []), _Turns(), _Notices(), later
    )
    assert sorted(woken.woken) == sorted([on_newer.machine_id, on_replaced.machine_id])
    assert await _state(session_factory, not_moved.machine_id) == ("stopped", "idle")
    async with session_factory() as session:
        record = await update_record(session, on_newer.machine_id, TARGET_IMAGE)
    assert record is not None and record.woken_at == later
    again = await sweep_box_updates(
        session_factory, _Pending(newer, []), _Turns(), _Notices(), later
    )
    assert again.woken == []


# ── an operator that named its movable boxes, gone quiet: nothing stopped ──


async def test_an_operator_that_named_its_movable_boxes_then_went_quiet_holds_every_stop(
    session_factory: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    """Its report is stale: Core can't tell which boxes it would move, and it
    moves none while away, so nothing is stopped, not even for a critical
    update's deadline. Wakes still owed still go."""
    machine_id = await _box(session_factory)
    await _reports(session_factory, machine_id, T0)
    await _operator(session_factory, T0, "b" * 12, movable=[_namespace(machine_id)])
    later = T0 + timedelta(minutes=10)
    pending = StoredPendingUpdates(session_factory, _target("critical"), MOVABLE_KEY)
    caplog.set_level("INFO")
    found = await pending.read(later)
    assert found == Pending(_target("critical"), [], True, silent=True)
    result = await sweep_box_updates(
        session_factory, pending, _Turns(), _Notices(), later
    )
    assert result.stopped == []
    await pending.read(later)
    assert caplog.text.count("isn't saying which boxes it would move") == 1
    # Back, naming them again: as before.
    await _operator(session_factory, later, "b" * 12, movable=[_namespace(machine_id)])
    back = await pending.read(later)
    assert machine_id in {b.machine_id for b in back.boxes} and not back.held
    assert "names its movable boxes again" in caplog.text


async def test_an_operator_reporting_without_its_movable_boxes_is_held_for_then_taken_for_an_older_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    await _report(session_factory, machine_id, OLD_DIGEST)
    await _operator(session_factory, T0, "b" * 12, movable=[])
    pending = StoredPendingUpdates(session_factory, None, MOVABLE_KEY)
    # Its summary without the list (it fell back, say), or no summary at all
    # (its saved progress is held): nothing stopped, within the grace.
    for short in ("b" * 12, None):
        at = T0 + timedelta(minutes=30)
        await _operator(session_factory, at, short)
        found = await pending.read(at)
        assert found.held and found.boxes == [], short
    # Two hours on, still without it: an operator from before (rolled back),
    # which has every box behind stopped, as today.
    late = T0 + MOVABLE_GRACE + timedelta(minutes=1)
    await _operator(session_factory, late, "b" * 12)
    found = await pending.read(late)
    assert machine_id in {b.machine_id for b in found.boxes} and not found.held


async def test_an_operator_that_never_named_movable_boxes_keeps_todays_behaviour(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An operator from before goes quiet: Core falls back to the configured
    target, as it always has."""
    machine_id = await _box(session_factory)
    await _reports(session_factory, machine_id, T0)
    await _operator(session_factory, T0, "b" * 12)
    found = await StoredPendingUpdates(
        session_factory, _target("critical"), MOVABLE_KEY
    ).read(T0 + timedelta(hours=1))
    assert not found.held and machine_id in {b.machine_id for b in found.boxes}


# ── a low or high deadline counts from the box's turn, not only publication ──


def test_a_low_or_high_deadline_counts_from_the_box_s_turn_if_later() -> None:
    turn = T0 + timedelta(hours=6)
    for severity, window in (("high", timedelta(hours=4)), ("low", timedelta(days=2))):
        target = _target(severity)
        assert target.for_box(turn).deadline() == turn + window
        assert target.for_box(T0 - timedelta(hours=1)).deadline() == T0 + window
        assert target.for_box(None) == target
    critical = _target("critical")
    assert critical.for_box(turn) == critical


async def test_a_box_whose_turn_came_late_gets_its_notice_and_full_window(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The canary gate held six hours: the box first named movable then is
    told an hour before its own four hours run out, not stopped at once."""
    machine_id = await _pending_box(session_factory)
    box = PendingBox(machine_id.machine_id, machine_id.owner_id, TENANT_ZERO_ID, True)
    target = _target("high")
    turn = T0 + timedelta(hours=6)
    pending, busy, notices = _Pending(target, [box]), _Turns(BUSY), _Notices()
    await _reports(session_factory, box.machine_id, turn)
    first = await sweep_box_updates(session_factory, pending, busy, notices, turn)
    assert first.stopped == [] and first.notified == []
    async with session_factory() as session:
        record = await update_record(session, box.machine_id, TARGET_IMAGE)
    assert record is not None and record.movable_at == turn
    later = turn + timedelta(hours=1)
    await sweep_box_updates(session_factory, pending, busy, notices, later)
    async with session_factory() as session:
        record = await update_record(session, box.machine_id, TARGET_IMAGE)
    assert record is not None and record.movable_at == turn  # stable
    deadline = turn + timedelta(hours=4)
    told = await sweep_box_updates(
        session_factory, pending, busy, notices, deadline - STOP_NOTICE
    )
    assert told.notified == [box.machine_id]
    assert notices.sent[0]["stop_at"] == deadline
    stopped = await sweep_box_updates(
        session_factory, pending, _Turns(), notices, deadline
    )
    assert stopped.stopped == [box.machine_id]


async def test_without_the_operator_naming_it_the_deadline_counts_from_publication(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)  # an operator that doesn't say
    target = _target("high")
    at = target.deadline()
    await _reports(session_factory, box.machine_id, at)
    result = await sweep_box_updates(
        session_factory, _Pending(target, [box]), _Turns(), _Notices(), at
    )
    assert result.stopped == [box.machine_id]


async def test_boxes_the_operator_names_are_marked_as_such(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    await _report(session_factory, machine_id, OLD_DIGEST)
    await _operator(session_factory, T0, "b" * 12, movable=[_namespace(machine_id)])
    found = await StoredPendingUpdates(session_factory, None, MOVABLE_KEY).read(T0)
    assert [b.named_movable for b in found.boxes if b.machine_id == machine_id] == [
        True
    ]


# ── stops per sweep are limited, deadline stops on a budget of their own ──


async def test_a_sweep_stops_at_most_its_limit_of_quiet_boxes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from switch_core.visibility.box_updates import StopLimits

    boxes = [await _pending_box(session_factory) for _ in range(5)]
    at = T0 + timedelta(minutes=10)
    for box in boxes:
        await _reports(session_factory, box.machine_id, at)
    pending = _Pending(_target(), boxes)
    limits = StopLimits(quiet=2, deadline=10)
    first = await sweep_box_updates(
        session_factory, pending, _Turns(), _Notices(), at, limits
    )
    assert len(first.stopped) == 2 and len(first.waiting) == 3
    pending.boxes = [b for b in boxes if b.machine_id not in first.stopped]
    second = await sweep_box_updates(
        session_factory, pending, _Turns(), _Notices(), at, limits
    )
    assert len(second.stopped) == 2
    assert not set(first.stopped) & set(second.stopped)


async def test_deadline_stops_have_their_own_budget(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A high update at its deadline: quiet stops can't use up its budget,
    and its stops are bounded too."""
    from switch_core.visibility.box_updates import StopLimits

    boxes = [await _pending_box(session_factory) for _ in range(4)]
    target = _target("high")
    told = target.deadline() - STOP_NOTICE
    for box in boxes:
        await _reports(session_factory, box.machine_id, told)
    pending = _Pending(target, boxes)
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), _Notices(), told)
    at = target.deadline()
    recent = TurnActivity(
        False, at - timedelta(minutes=1)
    )  # not quiet, no turn running
    for box in boxes:
        await _reports(session_factory, box.machine_id, at)
    result = await sweep_box_updates(
        session_factory,
        pending,
        _Turns(recent),
        _Notices(),
        at,
        StopLimits(quiet=1, deadline=3),
    )
    assert len(result.stopped) == 3 and len(result.waiting) == 1


def test_the_limits_come_from_the_settings() -> None:
    from switch_core.config import SwitchConfig

    fields = SwitchConfig.model_fields
    assert fields["hosted_box_update_stops_per_sweep"].default == 20
    assert fields["hosted_box_update_deadline_stops_per_sweep"].default == 50


# ── a stop decides on fresh reads under the box's lock ──


class _TurnStartsBeforeTheLock:
    """A turn that starts after anything the pass read before the box's
    lock: quiet to a read made without the lock, running to one made under
    it (the stop holds the machine's lock). A stop that decided on an earlier
    read would cut it off."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory
        self.under_lock: list[bool] = []

    async def __call__(
        self, served: Mapping[str, Any], now: datetime
    ) -> dict[str, TurnActivity]:
        found = {}
        for machine_id in served:
            async with self.session_factory() as session:
                free = await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"cloud-machine:{machine_id}"},
                )
                await session.rollback()
            locked = not free
            self.under_lock.append(locked)
            found[machine_id] = BUSY if locked else IDLE
        return found


async def test_a_turn_that_starts_between_the_pass_s_read_and_the_stop_keeps_the_box_awake(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    at = T0 + timedelta(minutes=10)
    await _reports(session_factory, box.machine_id, at)
    turns = _TurnStartsBeforeTheLock(session_factory)
    result = await sweep_box_updates(
        session_factory, _Pending(_target(), [box]), turns, _Notices(), at
    )
    # The pass's first read (one for every box, #2798) is made without the
    # lock and only skips a box; the read the stop decides on is under it.
    assert turns.under_lock == [False, True]
    assert result.stopped == [] and result.waiting == [box.machine_id]
    assert await _state(session_factory, box.machine_id) == ("running", None)


async def test_a_hold_that_starts_mid_pass_stops_nothing_more(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    at = T0 + timedelta(minutes=10)
    await _reports(session_factory, box.machine_id, at)
    pending = _Pending(_target(), [box])
    pending.held_now = True  # the operator paused after the pass read its report
    result = await sweep_box_updates(session_factory, pending, _Turns(), _Notices(), at)
    assert result.stopped == []
    assert await _state(session_factory, box.machine_id) == ("running", None)


async def test_the_fresh_read_before_a_stop_sees_the_operator_s_hold_and_movable_boxes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    machine_id = await _box(session_factory)
    await _report(session_factory, machine_id, OLD_DIGEST)
    await _operator(session_factory, T0, "b" * 12, movable=[_namespace(machine_id)])
    pending = StoredPendingUpdates(session_factory, None, MOVABLE_KEY)
    found = await pending.read(T0)
    target = found.target
    assert target is not None
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert await pending.still_pending(machine, target, T0)
        # Then the operator says it would move other boxes, or holds.
        await _operator(session_factory, T0, "b" * 12, movable=[])
        assert not await pending.still_pending(machine, target, T0)
        await _operator(
            session_factory,
            T0,
            "b" * 12,
            blocked=["paused"],
            movable=[_namespace(machine_id)],
        )
        assert not await pending.still_pending(machine, target, T0)


async def test_a_wake_another_process_settled_meanwhile_isn_t_made_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from switch_core.db.stores.box_update_store import record_woken_everywhere
    from switch_core.visibility.box_updates import wake_after_update

    box = await _pending_box(session_factory)
    at = T0 + timedelta(minutes=10)
    await _reports(session_factory, box.machine_id, at)
    await sweep_box_updates(
        session_factory, _Pending(_target(), [box]), _Turns(), _Notices(), at
    )
    await _reports(session_factory, box.machine_id, at, image=TARGET_DIGEST)
    async with session_factory() as session:
        await record_woken_everywhere(
            session, box.machine_id, at
        )  # another process woke it,
        await session.commit()  # and it has gone back to sleep idle since
    async with session_factory() as session:
        assert not await wake_after_update(session, box.machine_id, _target(), at)
        await session.commit()
    assert await _state(session_factory, box.machine_id) == ("stopped", "idle")


# ── a deadline stop always comes a full notice hour after the notice ──


@pytest.mark.parametrize("severity", ["high", "low"])
def test_past_the_deadline_a_box_never_told_is_told_first_and_given_the_hour(
    severity: str,
) -> None:
    target = _target(severity)
    late = target.deadline() + timedelta(days=1)
    assert due(target, late, None) == "notify"
    assert due(target, late, late) == "none"
    assert due(target, late + STOP_NOTICE - timedelta(seconds=1), late) == "none"
    assert due(target, late + STOP_NOTICE, late) == "stop"
    # A running turn is never cut within the hour, and only CUT_IN after it.
    assert not may_stop(target, BUSY, late + STOP_NOTICE, late)
    assert not may_stop(
        target, BUSY, late + STOP_NOTICE + CUT_IN - timedelta(seconds=1), late
    )
    assert may_stop(target, BUSY, late + STOP_NOTICE + CUT_IN, late)
    assert not may_stop(target, IDLE, late, None)  # never told: no deadline stop
    assert may_stop(target, IDLE, late + STOP_NOTICE, late)


async def test_a_resume_after_the_deadline_gives_the_full_hour_with_no_second_email(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The rollout was stopped past the box's deadline (its notice long
    gone), then resumed: its clock starts again and it gets its hour, and a
    running reply isn't cut within it. Its owner isn't emailed again: one
    email per box and update, as before."""
    pending_box = await _pending_box(session_factory)
    box = PendingBox(pending_box.machine_id, pending_box.owner_id, TENANT_ZERO_ID, True)
    target = _target("high")
    pending, notices = _Pending(target, [box]), _Notices()
    await _reports(session_factory, box.machine_id, T0)
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, T0)
    told = T0 + timedelta(hours=3)
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, told)
    assert len(notices.sent) == 1
    # Stopped (held) before the deadline, for a day.
    pending.held = pending.held_now = True
    await sweep_box_updates(
        session_factory,
        pending,
        _Turns(BUSY),
        notices,
        T0 + timedelta(hours=3, minutes=30),
    )
    pending.held = pending.held_now = False
    resumed = T0 + timedelta(days=1)
    await _reports(session_factory, box.machine_id, resumed)
    first = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, resumed
    )
    assert first.stopped == []
    # Its deadline counts from the resume again: told an hour before it.
    deadline = resumed + timedelta(hours=4)
    assert first.notified == []
    told_again = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, deadline - STOP_NOTICE
    )
    assert told_again.notified == [] and len(notices.sent) == 1
    for at in (deadline, deadline + CUT_IN - timedelta(seconds=1)):
        held = await sweep_box_updates(
            session_factory, pending, _Turns(BUSY), notices, at
        )
        assert held.stopped == [], at
    cut = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, deadline + CUT_IN
    )
    assert cut.stopped == [box.machine_id]


async def test_a_box_whose_deadline_counts_from_publication_is_told_and_given_the_hour_after_a_hold(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Told before its deadline, then the rollout is held past it and goes
    on: the old notice no longer counts, so the box gets the full hour from
    the resume, and a running reply isn't cut within it (no second email)."""
    box = await _pending_box(
        session_factory
    )  # an operator that doesn't name movable boxes
    target = _target("high")
    pending, notices = _Pending(target, [box]), _Notices()
    told = target.deadline() - STOP_NOTICE
    await _reports(session_factory, box.machine_id, told)
    first = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, told
    )
    assert first.notified == [box.machine_id]
    pending.held = pending.held_now = True
    held = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, told + timedelta(minutes=30)
    )
    assert held == SweepResult()
    pending.held = pending.held_now = False
    resumed = target.deadline() + timedelta(hours=6)
    await _reports(session_factory, box.machine_id, resumed)
    again = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, resumed
    )
    assert again.notified == [] and again.stopped == []
    assert len(notices.sent) == 1
    for at in (resumed + timedelta(minutes=30), resumed + STOP_NOTICE):
        waiting = await sweep_box_updates(
            session_factory, pending, _Turns(BUSY), notices, at
        )
        assert waiting.stopped == [], at
    cut = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, resumed + STOP_NOTICE + CUT_IN
    )
    assert cut.stopped == [box.machine_id]


# ── a hold Core never saw, and a stale notice ──


async def _generation(session_factory, generation: int, image: str = "b" * 12) -> None:  # type: ignore[no-untyped-def]
    from switch_core.db.stores.hosted_pool_store import record_rollout_generation

    async with session_factory() as session:
        await record_rollout_generation(session, image, generation)
        await session.commit()


async def test_a_hold_core_never_saw_still_brings_a_fresh_notice_and_the_full_hour(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The operator stopped and resumed between two sweeps: Core never saw
    `held`, but the operator's new generation makes the box's turn and its
    notice start again."""
    pending_box = await _pending_box(session_factory)
    box = PendingBox(pending_box.machine_id, pending_box.owner_id, TENANT_ZERO_ID, True)
    await _operator(session_factory, T0, "b" * 12, movable=[])
    target = _target("high")
    pending, notices = _Pending(target, [box]), _Notices()
    await _reports(session_factory, box.machine_id, T0)
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, T0)
    told = T0 + timedelta(hours=3)
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, told)
    assert len(notices.sent) == 1
    await _generation(session_factory, 1)  # held and resumed, unseen
    later = told + timedelta(hours=2)  # past the first deadline and its cut-in
    await _reports(session_factory, box.machine_id, later)
    after = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, later
    )
    assert after.stopped == [] and after.notified == []
    async with session_factory() as session:
        record = await update_record(
            session, box.machine_id, TARGET_IMAGE, generation=1
        )
    assert (
        record is not None and record.movable_at == later and record.notified_at is None
    )
    deadline = later + timedelta(hours=4)
    told_again = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, deadline - STOP_NOTICE
    )
    assert told_again.notified == [] and len(notices.sent) == 1  # one email, ever
    stays = await sweep_box_updates(
        session_factory,
        pending,
        _Turns(BUSY),
        notices,
        deadline + CUT_IN - timedelta(seconds=1),
    )
    assert stays.stopped == []


async def test_a_stale_notice_no_longer_counts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Told an hour before its deadline, then asleep for a day, awake behind
    again: the old notice is stale, so the full hour runs again before any
    stop (no second email)."""
    box = await _pending_box(session_factory)
    target = _target("high")
    pending, notices = _Pending(target, [box]), _Notices()
    told = target.deadline() - STOP_NOTICE
    await _reports(session_factory, box.machine_id, told)
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, told)
    back = told + timedelta(days=1)
    await _reports(session_factory, box.machine_id, back)
    result = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, back
    )
    assert result.notified == [] and result.stopped == []
    assert len(notices.sent) == 1
    hour = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, back + STOP_NOTICE
    )
    assert hour.stopped == []
    cut = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, back + STOP_NOTICE + CUT_IN
    )
    assert cut.stopped == [box.machine_id]


# ── critical: no notice hour, but the owner is told at once and a reply gets 15 minutes ──


async def test_a_critical_update_sends_no_email_and_cuts_a_reply_15_minutes_after_it_is_due(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    target = _target("critical")
    pending, notices = _Pending(target, [box]), _Notices()
    at = T0 + timedelta(hours=1)  # first seen awake behind an hour after publication
    await _reports(session_factory, box.machine_id, at)
    first = await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, at)
    assert first.notified == [] and first.stopped == [] and notices.sent == []
    early = await sweep_box_updates(
        session_factory,
        pending,
        _Turns(BUSY),
        notices,
        at + CUT_IN - timedelta(seconds=1),
    )
    assert early.stopped == []
    cut = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, at + CUT_IN
    )
    assert cut.stopped == [box.machine_id]


async def test_a_critical_update_after_a_resume_gives_a_running_reply_15_minutes_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = await _pending_box(session_factory)
    await _operator(session_factory, T0, "b" * 12, movable=[])
    target = _target("critical")
    pending, notices = _Pending(target, [box]), _Notices()
    await _reports(session_factory, box.machine_id, T0)
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, T0)
    await _generation(session_factory, 1)  # held and resumed
    later = T0 + timedelta(minutes=30)  # past the first notice's 15 minutes
    await _reports(session_factory, box.machine_id, later)
    again = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, later
    )
    assert again.notified == [] and again.stopped == []
    cut = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, later + CUT_IN
    )
    assert cut.stopped == [box.machine_id]


# ── stacked updates: the newest image, the highest urgency the box hasn't had ──

A_DIGEST = "sha256:" + "a" * 64  # the image before any update (OLD_DIGEST)
U1_IMAGE = f"registry.example/box@sha256:{'1' * 64}"
U2_IMAGE = f"registry.example/box@sha256:{'2' * 64}"


def _seen_list(*entries):  # type: ignore[no-untyped-def]
    from switch_core.db.stores.box_update_store import SeenTarget

    return [SeenTarget(digest_of(img)[:19], img, sev, at) for img, sev, at in entries]


def test_a_box_behind_on_a_critical_update_takes_the_next_one_as_critical() -> None:
    from switch_core.visibility.box_updates import pending_updates, stacked

    t1 = T0 + timedelta(hours=1)
    seen = _seen_list((U1_IMAGE, "critical", T0), (U2_IMAGE, "low", t1))
    target = UpdateTarget(U2_IMAGE, "low", t1)
    behind_both = stacked(target, pending_updates(seen, target, A_DIGEST), None)
    assert behind_both.severity == "critical" and behind_both.deadline() <= T0
    on_first = stacked(target, pending_updates(seen, target, digest_of(U1_IMAGE)), None)
    assert on_first == target  # low, as published
    unknown = stacked(target, pending_updates(seen, target, None), None)
    assert unknown.severity == "critical"


def test_low_then_low_is_low_and_high_then_low_keeps_the_high_deadline() -> None:
    from switch_core.visibility.box_updates import pending_updates, stacked

    t1 = T0 + timedelta(hours=1)
    target = UpdateTarget(U2_IMAGE, "low", t1)
    lows = _seen_list((U1_IMAGE, "low", T0), (U2_IMAGE, "low", t1))
    low = stacked(target, pending_updates(lows, target, A_DIGEST), None)
    assert low.severity == "low" and low.deadline() == T0 + timedelta(days=2)
    highs = _seen_list((U1_IMAGE, "high", T0), (U2_IMAGE, "low", t1))
    high = stacked(
        target, pending_updates(highs, target, A_DIGEST), t1 + timedelta(hours=2)
    )
    assert high.severity == "high" and high.deadline() == T0 + timedelta(hours=4)


def test_with_one_update_and_no_history_nothing_changes() -> None:
    from switch_core.visibility.box_updates import pending_updates, stacked

    target = _target("high")
    assert stacked(target, pending_updates([], target, A_DIGEST), None) == target
    one = _seen_list((TARGET_IMAGE, "high", T0))
    assert stacked(target, pending_updates(one, target, A_DIGEST), None) == target


async def test_a_box_behind_on_a_critical_update_gets_critical_handling_for_the_next(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Update 1 critical, then update 2 low: a box still on the image before
    1 is handled as critical (no email, a running reply cut 15 minutes after
    it's due); a box on update 1 takes 2 as low, with nothing due yet."""
    from switch_core.db.stores.box_update_store import record_target

    async with session_factory() as session:
        await record_target(
            session,
            image=U1_IMAGE,
            severity="critical",
            published_at=T0,
            source="config",
            now=T0,
        )
        await session.commit()
    behind, on_first = (
        await _pending_box(session_factory),
        await _pending_box(session_factory),
    )
    t1 = T0 + timedelta(hours=1)
    target = UpdateTarget(U2_IMAGE, "low", t1)
    at = t1 + timedelta(minutes=5)
    await _reports(session_factory, behind.machine_id, at, image=A_DIGEST)
    await _reports(session_factory, on_first.machine_id, at, image=digest_of(U1_IMAGE))
    behind = PendingBox(
        behind.machine_id, behind.owner_id, TENANT_ZERO_ID, False, A_DIGEST
    )
    on_first = PendingBox(
        on_first.machine_id,
        on_first.owner_id,
        TENANT_ZERO_ID,
        False,
        digest_of(U1_IMAGE),
    )
    pending, notices = _Pending(target, [behind, on_first]), _Notices()
    first = await sweep_box_updates(session_factory, pending, _Turns(BUSY), notices, at)
    assert first.notified == [] and first.stopped == [] and notices.sent == []
    cut = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), notices, at + CUT_IN
    )
    assert cut.stopped == [behind.machine_id]


async def test_the_update_history_is_kept_in_order_and_capped(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from switch_core.db.stores.box_update_store import (
        MAX_TARGETS,
        record_target,
        seen_targets,
    )

    for i in range(MAX_TARGETS + 3):
        async with session_factory() as session:
            await record_target(
                session,
                image=f"registry.example/box@sha256:{i:012x}{'0' * 52}",
                severity="low",
                published_at=T0,
                source="seen",
                now=T0 + timedelta(minutes=i),
            )
            await session.commit()
    # A fresh read, as after a Core restart: it's all in the database.
    async with session_factory() as session:
        seen = await seen_targets(session)
    assert len(seen) == MAX_TARGETS
    assert (
        seen[0].digest == f"sha256:{3:012x}"
        and seen[-1].digest == f"sha256:{MAX_TARGETS + 2:012x}"
    )
    # The operator reporting a target the configuration named never lowers its urgency.
    async with session_factory() as session:
        await record_target(
            session,
            image=U1_IMAGE,
            severity="critical",
            published_at=T0,
            source="config",
            now=T0 + timedelta(days=1),
        )
        await record_target(
            session,
            image=f"sha256:{'1' * 12}",
            severity="low",
            published_at=T0,
            source="operator",
            now=T0 + timedelta(days=1),
        )
        await session.commit()
        seen = await seen_targets(session)
    assert [t.severity for t in seen if t.digest == f"sha256:{'1' * 12}"] == [
        "critical"
    ]


async def test_a_target_named_again_comes_after_the_ones_between(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A rollback: the configuration names an earlier target again after a
    critical one. The critical one is behind it now, so a box on the earlier
    target isn't counted as missing a critical update (as in the operator's
    history), and naming it again later moves nothing."""
    from switch_core.db.stores.box_update_store import record_target, seen_targets
    from switch_core.visibility.critical_wake import behind_on_critical

    async def name(image: str, severity: str, at: datetime) -> list:
        async with session_factory() as session:
            await record_target(
                session,
                image=image,
                severity=severity,
                published_at=T0,
                source="config",
                now=at,
            )
            await session.commit()
            return await seen_targets(session)

    a, b = f"sha256:{'1' * 12}", f"sha256:{'2' * 12}"
    await name(U1_IMAGE, "high", T0)
    seen = await name(U2_IMAGE, "critical", T0 + timedelta(hours=1))
    assert [t.digest for t in seen] == [a, b]
    assert behind_on_critical(seen, f"sha256:{'1' * 64}", None)
    seen = await name(U1_IMAGE, "high", T0 + timedelta(hours=2))
    assert [t.digest for t in seen] == [b, a]
    assert not behind_on_critical(seen, f"sha256:{'1' * 64}", None)
    seen = await name(U1_IMAGE, "high", T0 + timedelta(hours=3))
    async with session_factory() as session:
        kept = await session.scalar(
            text("SELECT first_seen_at FROM box_update_targets WHERE digest = :d"),
            {"d": a},
        )
    assert kept == T0 + timedelta(hours=2)
    # The operator still reporting the critical target moves nothing.
    async with session_factory() as session:
        await record_target(
            session,
            image=b,
            severity="critical",
            published_at=T0,
            source="operator",
            now=T0 + timedelta(hours=4),
        )
        await session.commit()
        assert [t.digest for t in await seen_targets(session)] == [b, a]


async def test_the_operator_s_urgency_names_its_own_target(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """With no `HOSTED_BOX_UPDATE` for it, the operator's target takes the
    urgency the operator gives it (seen first as low)."""
    from switch_core.db.stores.box_update_store import record_target, seen_targets
    from switch_core.visibility.box_updates import _with_seen_urgency

    short = f"sha256:{'2' * 12}"
    async with session_factory() as session:
        await record_target(
            session, image=short, severity="low", published_at=T0, source="seen", now=T0
        )
        await record_target(
            session,
            image=short,
            severity="critical",
            published_at=T0,
            source="operator",
            now=T0,
        )
        await record_target(
            session, image=short, severity="low", published_at=T0, source="seen", now=T0
        )
        await session.commit()
        seen = await seen_targets(session)
    assert (
        _with_seen_urgency(UpdateTarget(short, "low", T0), seen).severity == "critical"
    )


# ── critical: no per-sweep stop limit by default ──


async def test_every_idle_box_behind_on_critical_is_stopped_in_one_sweep_whatever_the_limits(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from switch_core.visibility.box_updates import StopLimits

    idle = [await _pending_box(session_factory) for _ in range(30)]
    busy = [await _pending_box(session_factory) for _ in range(5)]
    for box in idle + busy:
        await _reports(session_factory, box.machine_id, T0)
    busy_ids = {b.machine_id for b in busy}

    class Turns:
        async def __call__(
            self, served: Mapping[str, Any], now: datetime
        ) -> dict[str, TurnActivity]:
            return {
                machine_id: BUSY
                if machine_id in busy_ids
                else TurnActivity(False, now - timedelta(minutes=1))
                for machine_id in served
            }

    pending = _Pending(_target("critical"), idle + busy)
    limits = StopLimits(quiet=1, deadline=1)
    first = await sweep_box_updates(
        session_factory, pending, Turns(), _Notices(), T0, limits
    )
    assert sorted(first.stopped) == sorted(b.machine_id for b in idle)
    assert not busy_ids & set(first.stopped)
    pending.boxes = busy
    cut = await sweep_box_updates(
        session_factory, pending, Turns(), _Notices(), T0 + CUT_IN, limits
    )
    assert sorted(cut.stopped) == sorted(busy_ids)


async def test_a_critical_stop_limit_can_be_set_as_a_safety_valve(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from switch_core.visibility.box_updates import StopLimits

    boxes = [await _pending_box(session_factory) for _ in range(6)]
    for box in boxes:
        await _reports(session_factory, box.machine_id, T0)
    result = await sweep_box_updates(
        session_factory,
        _Pending(_target("critical"), boxes),
        _Turns(),
        _Notices(),
        T0,
        StopLimits(quiet=1, deadline=1, critical=4),
    )
    assert len(result.stopped) == 4


# ── a box behind on a critical update never starts on the old image ──


async def _critical_published(session_factory) -> None:  # type: ignore[no-untyped-def]
    from switch_core.db.stores.box_update_store import record_target

    async with session_factory() as session:
        # The image the boxes run, an earlier update Core kept, then the critical one.
        await record_target(
            session,
            image=f"registry.example/box@{A_DIGEST}",
            severity="low",
            published_at=T0 - timedelta(days=7),
            source="config",
            now=T0 - timedelta(days=7),
        )
        await record_target(
            session,
            image=U1_IMAGE,
            severity="critical",
            published_at=T0,
            source="config",
            now=T0,
        )
        await session.commit()


async def _asleep_on(session_factory, image: str) -> str:  # type: ignore[no-untyped-def]
    machine_id = await _box(session_factory, stop_reason="idle", desired="stopped")
    await _report(session_factory, machine_id, image)
    return machine_id


async def _hold(session_factory, machine_id: str, now: datetime) -> bool:  # type: ignore[no-untyped-def]
    from switch_core.db.stores.hosted_machine_store import CloudMachineStore
    from switch_core.visibility.critical_wake import hold_for_critical

    async with session_factory() as session:
        machine = await CloudMachineStore().locked(session, machine_id)
        held = await hold_for_critical(session, machine, now)
        await session.commit()
    return held


async def test_a_message_to_a_box_behind_on_critical_holds_its_wake_until_it_is_moved(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _critical_published(session_factory)
    machine_id = await _asleep_on(session_factory, A_DIGEST)
    at = T0 + timedelta(minutes=1)
    assert await _hold(
        session_factory, machine_id, at
    )  # held, not woken on the old image
    assert await _state(session_factory, machine_id) == ("stopped", "idle")
    # The operator moves it: the scaler reports the new image, and the sweep wakes it.
    await _report(session_factory, machine_id, digest_of(U1_IMAGE))
    result = await sweep_box_updates(
        session_factory,
        _Pending(None, []),
        _Turns(),
        _Notices(),
        at + timedelta(seconds=15),
    )
    assert result.woken == [machine_id]
    assert await _state(session_factory, machine_id) == ("running", None)


async def test_a_held_wake_goes_ahead_on_the_old_image_after_the_hold_with_an_alert(
    session_factory: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    from switch_core.visibility.critical_wake import CRITICAL_WAKE_HOLD

    await _critical_published(session_factory)
    machine_id = await _asleep_on(session_factory, A_DIGEST)
    at = T0 + timedelta(minutes=1)
    assert await _hold(session_factory, machine_id, at)
    caplog.set_level("ERROR")
    early = await sweep_box_updates(
        session_factory,
        _Pending(None, []),
        _Turns(),
        _Notices(),
        at + timedelta(seconds=30),
    )
    assert early.woken == []
    late = await sweep_box_updates(
        session_factory,
        _Pending(None, []),
        _Turns(),
        _Notices(),
        at + CRITICAL_WAKE_HOLD,
    )
    assert late.woken == [machine_id]
    assert "ALERT" in caplog.text and "old image" in caplog.text


async def test_a_box_not_behind_on_critical_wakes_as_usual(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _critical_published(session_factory)
    on_it = await _asleep_on(session_factory, digest_of(U1_IMAGE))
    assert not await _hold(session_factory, on_it, T0 + timedelta(minutes=1))


async def test_a_box_woken_on_its_old_image_after_the_hold_isn_t_stopped_again_at_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The hold ran out with a critical target current: the box wakes on its old image for its message, and the same
    sweep (or the next) mustn't put it straight back to sleep before its reply can start. It's stopped as any box
    behind on critical once it has had `CUT_IN` up."""
    from switch_core.visibility.critical_wake import CRITICAL_WAKE_HOLD

    await _critical_published(session_factory)
    machine_id = await _asleep_on(session_factory, A_DIGEST)
    at = T0 + timedelta(minutes=1)
    assert await _hold(session_factory, machine_id, at)
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        box = PendingBox(machine_id, machine.owner_id, TENANT_ZERO_ID, False, A_DIGEST)
    target = UpdateTarget(U1_IMAGE, "critical", T0)
    pending = _Pending(target, [box])
    late = at + CRITICAL_WAKE_HOLD
    woken = await sweep_box_updates(
        session_factory, pending, _Turns(), _Notices(), late
    )
    assert woken.woken == [machine_id] and woken.stopped == []
    again = await sweep_box_updates(
        session_factory, pending, _Turns(), _Notices(), late + timedelta(seconds=15)
    )
    assert again.stopped == []
    assert await _state(session_factory, machine_id) == ("running", None)
    await _reports(session_factory, machine_id, late + CUT_IN, image=A_DIGEST)
    later = await sweep_box_updates(
        session_factory, pending, _Turns(), _Notices(), late + CUT_IN
    )
    assert later.stopped == [machine_id]


async def test_a_sweep_keeps_the_target_once_not_once_per_box(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop decided under each box's lock reads the update history fresh but never writes it: the target is
    kept once per sweep, not once per box."""
    from switch_core.visibility import box_updates

    writes: list[str] = []
    real = box_updates.record_target

    async def counted(session, **kw):  # type: ignore[no-untyped-def]
        writes.append(kw["image"])
        await real(session, **kw)

    monkeypatch.setattr(box_updates, "record_target", counted)
    boxes = [await _pending_box(session_factory) for _ in range(5)]
    at = T0 + timedelta(minutes=10)
    for box in boxes:
        await _reports(session_factory, box.machine_id, at)
    result = await sweep_box_updates(
        session_factory, _Pending(_target(), boxes), _Turns(), _Notices(), at
    )
    assert len(result.stopped) == 5 and len(writes) == 1


async def test_a_short_operator_silence_pauses_stops_but_keeps_every_box_s_clock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The operator quiet past `OPERATOR_FRESH` (a restart, a blip): nothing is stopped meanwhile, but each box's
    turn and notice stand. Only a real hold (paused, stopped) or a resume starts them again."""
    machine_id = await _box(session_factory)
    await _reports(session_factory, machine_id, T0)
    await _operator(session_factory, T0, "b" * 12, movable=[_namespace(machine_id)])
    pending = StoredPendingUpdates(session_factory, _target("high"), MOVABLE_KEY)
    told = T0 + timedelta(hours=3)
    await _operator(session_factory, told, "b" * 12, movable=[_namespace(machine_id)])
    await sweep_box_updates(session_factory, pending, _Turns(BUSY), _Notices(), told)
    async with session_factory() as session:
        before = await update_record(session, machine_id, TARGET_IMAGE)
    assert before is not None and before.movable_at == told
    quiet = told + timedelta(minutes=10)  # no report for 10 minutes
    result = await sweep_box_updates(
        session_factory, pending, _Turns(BUSY), _Notices(), quiet
    )
    assert result.stopped == []
    async with session_factory() as session:
        after = await update_record(session, machine_id, TARGET_IMAGE)
    assert after is not None and after.movable_at == told

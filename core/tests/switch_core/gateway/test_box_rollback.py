"""The box image rollout's automatic rollback, as Core takes it: stuck boxes
held asleep and woken once moved back, errors cleared, the per-target alerts
and their lists, the capacity pause, and Core's own retries of starts with no
room (`visibility.box_rollback`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from switch_core.db.models import CloudMachine, ServerAuditEvent
from switch_core.db.stores.box_update_store import record_target
from switch_core.delivery.recipient import CloudMachineState
from switch_core.visibility.alerts import Condition, open_alerts
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import box_namespace_for
from switch_core.visibility.box_rollback import (
    NO_ROOM_GAVE_UP,
    NO_ROOM_RETRIES,
    STUCK_WAKE_HOLD,
    hold_for_stuck,
    retry_no_room,
    rollback_lists,
    rollback_sweep,
)
from tests.switch_core.gateway.test_hosted_provisioner import (  # noqa: F401
    KEY,
    PROVISIONER,
    _bearer,
    provisioner_app,
)

SHORT = "c" * 12
TARGET = "sha256:" + "c" * 64
OLD = "sha256:" + "a" * 64


def _ns(machine_id: str) -> str:
    return box_namespace_for(box_keyed_id_at(KEY, machine_id, 0))


async def _set(app, **fields) -> None:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        for name, value in fields.items():
            setattr(machine, name, value)
        await session.commit()


async def _get(app) -> CloudMachine:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        machine = await session.get(CloudMachine, app.machine_id)
        assert machine is not None
        return machine


async def _say(app, **body):  # type: ignore[no-untyped-def]
    answer = await app.client.post(
        "/hosted-provisioner/rollout/health",
        json={"image": SHORT, "check": [], **body},
        headers=_bearer(PROVISIONER),
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


async def _open(app, condition: Condition) -> list:  # type: ignore[no-untyped-def]
    async with app.factory() as session:
        return await open_alerts(session, (condition,))


async def test_a_stuck_box_is_held_asleep_then_woken_once_moved_back_if_a_wake_waited(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    now = datetime.now(UTC)
    # Awake on the target and never ready there: put to sleep so it can be moved.
    await _set(
        app,
        backend="box",
        state="provisioning",
        desired_state="running",
        heartbeat={"box": {"image": TARGET}},
    )
    answer = await _say(app, stuck=[_ns(app.machine_id)])
    assert answer["rollback"] is True
    machine = await _get(app)
    assert machine.stuck_at is not None
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")
    # A message: held, and the room is told it's being updated.
    assert hold_for_stuck(machine, now)
    await _set(
        app,
        wake_held_at=machine.wake_held_at,
        state="error",
        error_code="machine_connect_timeout",
    )
    assert CloudMachineState.of(await _get(app)).updating
    # Moved back: error cleared, and woken because a wake waited.
    await _set(app, heartbeat={"box": {"image": OLD}})
    await _say(app, rolled_back=[_ns(app.machine_id)])
    machine = await _get(app)
    assert machine.stuck_at is None and machine.wake_held_at is None
    assert (machine.error_code, machine.desired_state) == (None, "running")
    assert machine.rolled_back_target == SHORT


async def test_a_box_moved_back_that_nobody_is_using_stays_asleep(
    provisioner_app,  # noqa: F811
) -> None:
    """Scale: a large rollback never wakes every box at once."""
    app = provisioner_app
    await _set(
        app,
        backend="box",
        state="error",
        error_code="no_room",
        error="no room",
        desired_state="stopped",
        stop_reason=None,
        heartbeat={"box": {"image": TARGET}},
    )
    await _say(app, stuck=[_ns(app.machine_id)])
    await _set(app, heartbeat={"box": {"image": OLD}})
    await _say(app, rolled_back=[_ns(app.machine_id)])
    machine = await _get(app)
    assert (machine.state, machine.desired_state, machine.stop_reason) == (
        "stopped",
        "stopped",
        "idle",
    )
    assert machine.error is None and machine.error_code is None


async def test_a_stuck_hold_lets_the_wake_go_after_its_limit() -> None:
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    machine = CloudMachine(desired_state="stopped", stop_reason="idle", stuck_at=now)
    assert hold_for_stuck(machine, now + timedelta(minutes=1))
    assert not hold_for_stuck(machine, now + STUCK_WAKE_HOLD + timedelta(seconds=1))
    assert not hold_for_stuck(
        CloudMachine(desired_state="stopped", stop_reason="idle"), now
    )


async def test_failed_rollbacks_are_one_alert_for_the_target_with_the_boxes(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(app, backend="box", state="error", heartbeat={"box": {"image": OLD}})
    await _say(app, rollback_failed=[_ns(app.machine_id)])
    await rollback_sweep(app.factory, KEY, now)
    [alert] = await _open(app, Condition.BOX_ROLLBACK_FAILED)
    assert (alert.target_id, alert.figure) == (SHORT, 1.0)
    async with app.factory() as session:
        figures, boxes = (await rollback_lists(session, KEY)).live()
    assert boxes[(Condition.BOX_ROLLBACK_FAILED.value, SHORT)] == [
        box_keyed_id_at(KEY, app.machine_id, 0)
    ]
    # Ready since (on its old image): off the list, and the alert clears.
    await _set(
        app, state="ready", running_observed_at=datetime.now(UTC) + timedelta(seconds=1)
    )
    await rollback_sweep(app.factory, KEY, now + timedelta(minutes=1))
    assert await _open(app, Condition.BOX_ROLLBACK_FAILED) == []


async def test_a_box_held_back_on_a_critical_update_stays_listed_until_it_runs_it(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    now = datetime.now(UTC)
    async with app.factory() as session:
        await record_target(
            session,
            image=f"sha256:{SHORT}",
            severity="critical",
            published_at=now,
            source="operator",
            now=now,
        )
        await session.commit()
    await _set(app, backend="box", state="stopped", heartbeat={"box": {"image": OLD}})
    await _say(app, rolled_back=[_ns(app.machine_id)])
    await rollback_sweep(app.factory, KEY, now)
    [alert] = await _open(app, Condition.BOX_HELD_BACK_ON_CRITICAL)
    assert (alert.target_id, alert.figure) == (SHORT, 1.0)
    # The target changes: still listed, it still runs an older version.
    async with app.factory() as session:
        await record_target(
            session,
            image="sha256:" + "d" * 12,
            severity="low",
            published_at=now + timedelta(hours=1),
            source="operator",
            now=now + timedelta(hours=1),
        )
        await session.commit()
    await rollback_sweep(app.factory, KEY, now + timedelta(hours=1))
    assert len(await _open(app, Condition.BOX_HELD_BACK_ON_CRITICAL)) == 1
    # It came up on a newer target: cleared, and the box's mark too.
    await _set(
        app,
        state="ready",
        running_observed_at=datetime.now(UTC) + timedelta(seconds=1),
        heartbeat={"box": {"image": "sha256:" + "d" * 64}},
    )
    await rollback_sweep(app.factory, KEY, now + timedelta(hours=2))
    assert await _open(app, Condition.BOX_HELD_BACK_ON_CRITICAL) == []
    assert (await _get(app)).rolled_back_target is None


async def test_the_capacity_pause_pages_and_no_room_boxes_are_named(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    await _set(app, backend="box", state="error", error_code="no_room")
    answer = await _say(app, check=[_ns(app.machine_id)], capacity_pause=True)
    assert answer["no_room"] == [_ns(app.machine_id)]
    [alert] = await _open(app, Condition.ROLLOUT_CAPACITY_PAUSE)
    assert alert.target_id == SHORT
    await _say(app, capacity_pause=False)
    assert await _open(app, Condition.ROLLOUT_CAPACITY_PAUSE) == []


async def test_a_box_left_for_a_person_gets_a_warning_of_its_own(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    await _set(app, backend="box")
    await _say(app, left_for_a_person=[_ns(app.machine_id)])
    [alert] = await _open(app, Condition.BOX_STUCK_LEFT_FOR_A_PERSON)
    assert alert.target_id == box_keyed_id_at(KEY, app.machine_id, 0)
    # A question that doesn't say (an operator asking whether Core takes the
    # fields, say, just after a restart) clears nothing.
    await _say(app)
    assert len(await _open(app, Condition.BOX_STUCK_LEFT_FOR_A_PERSON)) == 1
    await _say(app, left_for_a_person=[])
    assert await _open(app, Condition.BOX_STUCK_LEFT_FOR_A_PERSON) == []


async def test_an_older_operator_sends_none_of_it_and_nothing_changes(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    await _set(app, backend="box", state="ready")
    await _say(app, check=[_ns(app.machine_id)])
    machine = await _get(app)
    assert machine.stuck_at is None and machine.rolled_back_at is None


async def test_core_retries_a_start_with_no_room_on_its_schedule_then_tells_its_owner(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    start = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="error",
        error_code="no_room",
        desired_state="stopped",
        stop_reason=None,
    )
    assert await retry_no_room(app.factory, KEY, start) == []
    machine = await _get(app)
    assert machine.no_room_retry_at == start + NO_ROOM_RETRIES[0]
    at = start
    for i, delay in enumerate(NO_ROOM_RETRIES):
        at = at + delay
        assert await retry_no_room(app.factory, KEY, at) == [app.machine_id], i
        machine = await _get(app)
        assert (machine.state, machine.desired_state) == ("queued", "running")
        assert machine.no_room_retries == i + 1
        # No room again.
        await _set(
            app,
            state="error",
            error_code="no_room",
            desired_state="stopped",
            stop_reason=None,
        )
    await retry_no_room(app.factory, KEY, at + timedelta(seconds=1))
    machine = await _get(app)
    assert machine.error == NO_ROOM_GAVE_UP and machine.no_room_retry_at is None
    [alert] = await _open(app, Condition.BOX_NO_ROOM_GAVE_UP)
    assert alert.target_id == box_keyed_id_at(KEY, app.machine_id, 0)
    # Given up: no more retries until someone presses Retry.
    assert await retry_no_room(app.factory, KEY, at + timedelta(hours=5)) == []


async def test_a_box_that_starts_is_cleared_of_its_no_room_schedule(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="error",
        error_code="no_room",
        desired_state="stopped",
        stop_reason=None,
    )
    await retry_no_room(app.factory, KEY, now)
    await retry_no_room(app.factory, KEY, now + NO_ROOM_RETRIES[0])
    await _set(app, state="ready")
    await retry_no_room(app.factory, KEY, now + timedelta(hours=1))
    machine = await _get(app)
    assert machine.no_room_retry_at is None and machine.no_room_retries is None


async def test_no_audit_row_names_a_person(provisioner_app) -> None:  # noqa: F811
    app = provisioner_app
    await _set(app, backend="box", state="error", heartbeat={"box": {"image": OLD}})
    await _say(app, rollback_failed=[_ns(app.machine_id)])
    await rollback_sweep(app.factory, KEY, datetime.now(UTC))
    async with app.factory() as session:
        rows = list(await session.scalars(select(ServerAuditEvent)))
    assert all(app.machine_id not in str(r.details) for r in rows)


async def test_a_stuck_box_core_thinks_is_up_is_still_put_to_sleep_unless_a_session_runs(
    provisioner_app,  # noqa: F811
) -> None:
    """Found on a local cluster: a crash loop reads as up between restarts, and
    it waited for Core's own give-up to sleep before it could be moved back."""
    app = provisioner_app
    await _set(
        app,
        backend="box",
        state="ready",
        desired_state="running",
        heartbeat={"box": {"image": TARGET}},
    )
    await _say(app, stuck=[_ns(app.machine_id)])
    assert (await _get(app)).desired_state == "stopped"
    await _set(
        app,
        desired_state="running",
        stop_reason=None,
        stuck_at=None,
        heartbeat={
            "box": {"image": TARGET},
            "controllers": {"w": {"sessions_running": 1}},
        },
    )
    await _say(app, stuck=[_ns(app.machine_id)])
    assert (await _get(app)).desired_state == "running"


async def test_a_box_no_longer_listed_as_stuck_is_let_go_and_a_waiting_wake_goes_ahead(
    provisioner_app,  # noqa: F811
) -> None:
    """QA: `stuck_at` was cleared only by a rollback. A box the operator no
    longer lists (left for a person, come ready, or the target changed) must
    not stay held."""
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        heartbeat={"box": {"image": TARGET}},
    )
    await _say(app, stuck=[_ns(app.machine_id)])
    machine = await _get(app)
    assert hold_for_stuck(machine, now)
    await _set(app, wake_held_at=now)
    # Asked without the field: nothing changes.
    await _say(app)
    assert (await _get(app)).stuck_at is not None
    await _say(app, stuck=[])
    machine = await _get(app)
    assert machine.stuck_at is None and machine.wake_held_at is None
    assert machine.desired_state == "running"


async def test_a_box_with_a_room_retry_pending_still_reads_as_no_room(
    provisioner_app,  # noqa: F811
) -> None:
    """QA: a retry clears the error for a moment; the capacity pause must not
    end then, so Core keeps naming the box."""
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="error",
        error_code="no_room",
        desired_state="stopped",
        stop_reason=None,
    )
    await retry_no_room(app.factory, KEY, now)
    await retry_no_room(app.factory, KEY, now + NO_ROOM_RETRIES[0])
    machine = await _get(app)
    assert machine.error_code is None and machine.no_room_retry_at is not None
    answer = await _say(app, check=[_ns(app.machine_id)])
    assert answer["no_room"] == [_ns(app.machine_id)]


async def test_the_first_room_retry_waits_ten_minutes(provisioner_app) -> None:  # noqa: F811
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="error",
        error_code="no_room",
        desired_state="stopped",
        stop_reason=None,
    )
    assert await retry_no_room(app.factory, KEY, now) == []
    assert await retry_no_room(app.factory, KEY, now + timedelta(minutes=9)) == []
    assert await retry_no_room(app.factory, KEY, now + timedelta(minutes=10)) == [
        app.machine_id
    ]


async def test_the_no_room_warning_clears_once_the_box_starts(provisioner_app) -> None:  # noqa: F811
    from switch_core.visibility.alerts import Verdict, apply_alert

    app = provisioner_app
    now = datetime.now(UTC)
    target = box_keyed_id_at(KEY, app.machine_id, 0)
    await apply_alert(
        app.factory, Verdict(Condition.BOX_NO_ROOM_GAVE_UP, target, True, 26.0), now
    )
    await _set(app, backend="box", state="error", error_code="no_room")
    await retry_no_room(app.factory, KEY, now)
    assert len(await _open(app, Condition.BOX_NO_ROOM_GAVE_UP)) == 1
    await _set(app, state="ready", error_code=None, no_room_retry_at=None)
    await retry_no_room(app.factory, KEY, now + timedelta(minutes=1))
    assert await _open(app, Condition.BOX_NO_ROOM_GAVE_UP) == []


async def test_a_capacity_pause_for_an_earlier_target_clears_when_the_target_changes(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    await _set(app, backend="box")
    await _say(app, capacity_pause=True)
    assert [
        a.target_id for a in await _open(app, Condition.ROLLOUT_CAPACITY_PAUSE)
    ] == [SHORT]
    answer = await app.client.post(
        "/hosted-provisioner/rollout/health",
        json={"image": "d" * 12, "check": [], "capacity_pause": False},
        headers=_bearer(PROVISIONER),
    )
    assert answer.status_code == 200
    assert await _open(app, Condition.ROLLOUT_CAPACITY_PAUSE) == []


async def test_a_rolled_back_box_is_neither_stopped_by_the_sweep_nor_held_for_a_critical_move(
    provisioner_app,  # noqa: F811
) -> None:
    from switch_core.db.stores.hosted_pool_store import record_operator
    from switch_core.visibility.box_updates import StoredPendingUpdates, UpdateTarget
    from switch_core.visibility.critical_wake import hold_for_critical

    app = provisioner_app
    now = datetime.now(UTC)
    async with app.factory() as session:
        await record_target(
            session,
            image=f"sha256:{'a' * 12}",
            severity="low",
            published_at=now - timedelta(days=1),
            source="config",
            now=now - timedelta(days=1),
        )
        await record_target(
            session,
            image=f"sha256:{SHORT}",
            severity="critical",
            published_at=now,
            source="operator",
            now=now,
        )
        await record_operator(
            session,
            template_revision=None,
            capabilities=[],
            now=now,
            rollout={"image": SHORT, "stage": "critical", "boxes": {}, "blocked": []},
        )
        await session.commit()
    await _set(
        app,
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        heartbeat={"box": {"image": OLD}},
        rolled_back_target=SHORT,
        rolled_back_at=now,
    )
    machine = await _get(app)
    async with app.factory() as session:
        assert not await hold_for_critical(session, machine, now)
    pending = StoredPendingUpdates(app.factory, None)
    await _set(app, desired_state="running", stop_reason=None, state="ready")
    assert not await pending.still_pending(
        await _get(app), UpdateTarget(f"sha256:{SHORT}", "critical", now), now
    )


async def test_a_box_moved_back_keeps_its_marks_while_its_last_report_is_stale(
    provisioner_app,  # noqa: F811
) -> None:
    """Asleep after its rollback, a box's last report still names the target it
    was stuck on. That isn't a sign it runs the target: its marks stay until it
    comes up on the target (or newer) after it was moved back."""
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        running_observed_at=now - timedelta(hours=1),
        heartbeat={"box": {"image": TARGET}},
    )
    await _say(app, rolled_back=[_ns(app.machine_id)])
    await _say(app, rollback_failed=[_ns(app.machine_id)])
    await rollback_sweep(app.factory, KEY, now + timedelta(minutes=1))
    machine = await _get(app)
    assert machine.rolled_back_target == SHORT
    assert machine.rolled_back_at is not None
    assert machine.rollback_failed_at is not None
    # Ready, but last seen up before it was moved back: still kept.
    await _set(app, state="ready")
    await rollback_sweep(app.factory, KEY, now + timedelta(minutes=2))
    machine = await _get(app)
    assert machine.rolled_back_target == SHORT
    assert machine.rollback_failed_at is not None
    # Came up on the target after it was moved back: cleared.
    await _set(app, running_observed_at=datetime.now(UTC) + timedelta(seconds=1))
    await rollback_sweep(app.factory, KEY, now + timedelta(minutes=3))
    machine = await _get(app)
    assert machine.rolled_back_target is None
    assert machine.rolled_back_at is None
    assert machine.rollback_failed_at is None


async def test_a_deleted_box_loses_its_rollback_marks(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    await _set(app, backend="box", state="stopped", heartbeat={"box": {"image": OLD}})
    await _say(app, rolled_back=[_ns(app.machine_id)])
    await _set(app, state="deleted")
    await rollback_sweep(app.factory, KEY, datetime.now(UTC))
    assert (await _get(app)).rolled_back_at is None


async def test_a_held_wake_never_starts_a_box_its_owner_stopped(
    provisioner_app,  # noqa: F811
) -> None:
    """Moved back with a wake waiting, but its owner has since turned it off:
    the wake is let go, and the box stays off."""
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        heartbeat={"box": {"image": TARGET}},
    )
    await _say(app, stuck=[_ns(app.machine_id)])
    await _set(app, wake_held_at=now, stop_reason="owner")
    await _say(app, rolled_back=[_ns(app.machine_id)])
    machine = await _get(app)
    assert machine.wake_held_at is None
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "owner")


async def test_a_held_wake_let_go_when_no_longer_stuck_never_starts_an_owner_stopped_box(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        heartbeat={"box": {"image": TARGET}},
    )
    await _say(app, stuck=[_ns(app.machine_id)])
    await _set(app, wake_held_at=now, stop_reason="owner")
    # No longer stuck (left for a person, or the target changed).
    await _say(app, stuck=[])
    machine = await _get(app)
    assert machine.stuck_at is None and machine.wake_held_at is None
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "owner")


async def test_a_held_wake_never_starts_a_deleted_box(
    provisioner_app,  # noqa: F811
) -> None:
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        heartbeat={"box": {"image": TARGET}},
    )
    await _say(app, stuck=[_ns(app.machine_id)])
    await _set(app, wake_held_at=now, state="deleted")
    await _say(app, stuck=[])
    machine = await _get(app)
    assert machine.state == "deleted"
    assert machine.desired_state == "stopped"


async def test_a_box_core_gave_up_on_no_longer_reads_as_waiting_for_room(
    provisioner_app,  # noqa: F811
) -> None:
    """QA: once Core has given up its retries (and warned, A26), the box no
    longer holds the rollout's capacity pause."""
    app = provisioner_app
    start = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="error",
        error_code="no_room",
        desired_state="stopped",
        stop_reason=None,
    )
    await retry_no_room(app.factory, KEY, start)
    at = start
    for delay in NO_ROOM_RETRIES:
        at = at + delay
        await retry_no_room(app.factory, KEY, at)
        await _set(
            app,
            state="error",
            error_code="no_room",
            desired_state="stopped",
            stop_reason=None,
        )
        assert (await _say(app, check=[_ns(app.machine_id)]))["no_room"] == [
            _ns(app.machine_id)
        ]
    await retry_no_room(app.factory, KEY, at + timedelta(seconds=1))
    assert len(await _open(app, Condition.BOX_NO_ROOM_GAVE_UP)) == 1
    assert (await _say(app, check=[_ns(app.machine_id)]))["no_room"] == []


async def test_an_asleep_box_with_a_room_retry_pending_no_longer_waits_for_room(
    provisioner_app,  # noqa: F811
) -> None:
    """QA's repro: a no-room box put back to sleep is never started by Core's
    retry (a stop someone made is kept), so it isn't waiting for room, and its
    schedule is let go rather than kept pending for good."""
    app = provisioner_app
    now = datetime.now(UTC)
    await _set(
        app,
        backend="box",
        state="error",
        error_code="no_room",
        desired_state="stopped",
        stop_reason="idle",
    )
    await retry_no_room(app.factory, KEY, now)
    assert (await _say(app, check=[_ns(app.machine_id)]))["no_room"] == [
        _ns(app.machine_id)
    ]
    await retry_no_room(app.factory, KEY, now + NO_ROOM_RETRIES[0])
    machine = await _get(app)
    assert machine.error_code is None and machine.desired_state == "stopped"
    assert (await _say(app, check=[_ns(app.machine_id)]))["no_room"] == []
    await retry_no_room(
        app.factory, KEY, now + NO_ROOM_RETRIES[0] + timedelta(minutes=1)
    )
    machine = await _get(app)
    assert machine.no_room_retry_at is None and machine.no_room_retries is None

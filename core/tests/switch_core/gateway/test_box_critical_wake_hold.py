"""A message to an asleep box behind on a critical box image update never
starts it on the old image: the wake is held for the operator to move it
first, and the hosted sweep wakes it on the new image, or after the hold on
the old one with an alert. Pins `cloud_controllers.wake_controller_machine`
with `visibility.critical_wake`. Against Postgres, with real agent
management."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.stores.box_update_store import record_target
from switch_core.gateway.cloud_controllers import wake_controller_machine
from switch_core.visibility.alerts import SEVERITY, Condition, open_alerts
from switch_core.visibility.critical_wake import CRITICAL_WAKE_HOLD, release_held_wakes
from tests.switch_core.gateway.test_cloud_controller_machines import (
    _claim,
    _enroll,
    _hosted_app,
    _machine,
    _prepare,
    _update,
    reported,  # noqa: F401  (fixture)
)
from tests.switch_core.management.harness import Harness, add_member, build_harness
from tests.telemetry_records import RecordingSink

OLD = "sha256:" + "a" * 64
CRITICAL = "registry.example/box@sha256:" + "1" * 64


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


@pytest.fixture(autouse=True)
def _keyed_id_key():  # type: ignore[no-untyped-def]
    from switch_core.visibility.dependencies import set_process_keyed_id_key
    from switch_core.visibility.keyed_id import KeyedIdKey

    set_process_keyed_id_key(
        KeyedIdKey(b"a-made-up-test-key-of-thirty-two-bytes-or-more", "k1")
    )
    yield
    set_process_keyed_id_key(None)


async def _asleep_box(harness: Harness) -> tuple[str, str]:
    owner = await add_member(harness.session_factory, "ada")
    machine = await _claim(harness.session_factory, owner)
    async with _hosted_app(harness.session_factory, owner) as hosted:
        code = (await _prepare(hosted, machine.id))["controllers"][0]["enrollment_code"]
        async with harness.client() as client:
            enrolled = await _enroll(client, code)
    await _update(
        harness.session_factory,
        machine.id,
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        heartbeat={"box": {"image": OLD}},
    )
    now = datetime.now(UTC)
    async with harness.session_factory() as session:
        # The image the box runs, an earlier update Core kept, then the critical one.
        await record_target(
            session,
            image=f"registry.example/box@{OLD}",
            severity="low",
            published_at=now - timedelta(days=7),
            source="config",
            now=now - timedelta(days=7),
        )
        await record_target(
            session,
            image=CRITICAL,
            severity="critical",
            published_at=now,
            source="config",
            now=now,
        )
        await session.commit()
    return machine.id, enrolled["controller_id"]


async def _message(harness: Harness, controller_id: str, now: datetime) -> None:
    async with harness.session_factory() as session:
        await wake_controller_machine(session, controller_id, now, "message")
        await session.commit()


async def test_it_is_moved_first_then_woken_on_the_new_image(
    harness: Harness,
    reported: RecordingSink,  # noqa: F811
) -> None:
    machine_id, controller_id = await _asleep_box(harness)
    now = datetime.now(UTC)
    await _message(harness, controller_id, now)
    held = await _machine(harness.session_factory, machine_id)
    assert held.desired_state == "stopped" and held.wake_held_at is not None
    # The operator moved it; the sweep wakes it.
    await _update(
        harness.session_factory,
        machine_id,
        heartbeat={"box": {"image": CRITICAL.split("@")[1]}},
    )
    assert await release_held_wakes(
        harness.session_factory, now + timedelta(seconds=10)
    ) == [machine_id]
    woken = await _machine(harness.session_factory, machine_id)
    assert woken.desired_state == "running" and woken.wake_held_at is None


async def test_with_the_operator_down_it_wakes_on_the_old_image_after_the_hold(
    harness: Harness,
    reported: RecordingSink,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    machine_id, controller_id = await _asleep_box(harness)
    now = datetime.now(UTC)
    await _message(harness, controller_id, now)
    assert (
        await release_held_wakes(harness.session_factory, now + timedelta(seconds=30))
        == []
    )
    caplog.set_level("ERROR")
    assert await release_held_wakes(
        harness.session_factory, now + CRITICAL_WAKE_HOLD
    ) == [machine_id]
    assert (
        await _machine(harness.session_factory, machine_id)
    ).desired_state == "running"
    assert "Box update ALERT" in caplog.text
    # A paging alert, named by the box's keyed id only.
    async with harness.session_factory() as session:
        alerts = await open_alerts(session, (Condition.BOX_WOKEN_ON_OLD_IMAGE,))
    assert [a.target_id for a in alerts] == [await _box_keyed_id(harness, machine_id)]
    assert SEVERITY[Condition.BOX_WOKEN_ON_OLD_IMAGE] == "critical"
    # Once it's moved (at its next sleep), the alert clears.
    await _update(
        harness.session_factory,
        machine_id,
        heartbeat={"box": {"image": CRITICAL.split("@")[1]}},
    )
    await release_held_wakes(
        harness.session_factory, now + CRITICAL_WAKE_HOLD + timedelta(minutes=1)
    )
    async with harness.session_factory() as session:
        assert await open_alerts(session, (Condition.BOX_WOKEN_ON_OLD_IMAGE,)) == []


async def _box_keyed_id(harness: Harness, machine_id: str) -> str:
    from switch_core.visibility.box_identity import box_keyed_id_at
    from switch_core.visibility.dependencies import process_keyed_id_key

    key = process_keyed_id_key()
    assert key is not None
    machine = await _machine(harness.session_factory, machine_id)
    return box_keyed_id_at(key, machine_id, machine.box_generation or 0)


def test_a_box_whose_wake_is_held_reads_as_starting_not_removed() -> None:
    """A message to a box held for a critical update's move: the room is told it's starting (it is, once moved),
    never that it was removed, including for a box whose pause or turn-off was just lifted."""
    from switch_core.db.models import CloudMachine
    from switch_core.delivery.recipient import CloudMachineState

    held = CloudMachine(
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
        revision=3,
        backend="box",
        wake_held_at=datetime.now(UTC),
    )
    assert CloudMachineState.of(held).starting
    held.wake_held_at = None
    assert not CloudMachineState.of(held).starting


async def test_the_old_image_alert_clears_once_the_box_is_deleted(
    harness: Harness,
    reported: RecordingSink,  # noqa: F811
) -> None:
    machine_id, controller_id = await _asleep_box(harness)
    now = datetime.now(UTC)
    await _message(harness, controller_id, now)
    await release_held_wakes(harness.session_factory, now + CRITICAL_WAKE_HOLD)
    async with harness.session_factory() as session:
        assert await open_alerts(session, (Condition.BOX_WOKEN_ON_OLD_IMAGE,))
    await _update(
        harness.session_factory, machine_id, state="deleted", desired_state="deleted"
    )
    await release_held_wakes(
        harness.session_factory, now + CRITICAL_WAKE_HOLD + timedelta(minutes=1)
    )
    async with harness.session_factory() as session:
        assert await open_alerts(session, (Condition.BOX_WOKEN_ON_OLD_IMAGE,)) == []


async def test_no_old_image_alert_for_a_box_that_wasn_t_woken(
    harness: Harness,
    reported: RecordingSink,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from switch_core.db.stores.hosted_machine_store import (
        CloudMachineConflict,
        CloudMachineStore,
    )

    machine_id, controller_id = await _asleep_box(harness)
    now = datetime.now(UTC)
    await _message(harness, controller_id, now)

    def refuse(self, machine, now):  # type: ignore[no-untyped-def]
        raise CloudMachineConflict("refused")

    monkeypatch.setattr(CloudMachineStore, "start", refuse)
    caplog.set_level("ERROR")
    assert (
        await release_held_wakes(harness.session_factory, now + CRITICAL_WAKE_HOLD)
        == []
    )
    async with harness.session_factory() as session:
        assert await open_alerts(session, (Condition.BOX_WOKEN_ON_OLD_IMAGE,)) == []
    assert "woken on its old image" not in caplog.text


async def _operator_stopped(harness: Harness, now: datetime) -> None:
    from switch_core.db.stores.hosted_pool_store import record_operator

    async with harness.session_factory() as session:
        await record_operator(
            session,
            template_revision=None,
            capabilities=[],
            now=now,
            rollout={
                "image": CRITICAL.split("sha256:")[1][:12],
                "stage": "critical",
                "boxes": {},
                "blocked": ["stopped_box_not_ready"],
            },
        )
        await session.commit()


async def test_no_wake_is_held_and_no_alert_raised_while_the_rollout_is_stopped(
    harness: Harness,
    reported: RecordingSink,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Found by QA: a stopped critical rollout moves nothing, so every held
    wake ran out into a wake on the old image with an alert of its own, one
    per box, on top of the rollout's own stop. While it's paused or stopped
    nothing is held, and a wake held before is let go without an alert."""
    machine_id, controller_id = await _asleep_box(harness)
    now = datetime.now(UTC)
    await _message(harness, controller_id, now)
    assert (
        await _machine(harness.session_factory, machine_id)
    ).wake_held_at is not None
    await _operator_stopped(harness, now)
    caplog.set_level("ERROR")
    assert await release_held_wakes(
        harness.session_factory, now + timedelta(seconds=5)
    ) == [machine_id]
    woken = await _machine(harness.session_factory, machine_id)
    assert woken.desired_state == "running" and woken.woken_old_at is None
    assert "Box update ALERT" not in caplog.text
    async with harness.session_factory() as session:
        assert await open_alerts(session, (Condition.BOX_WOKEN_ON_OLD_IMAGE,)) == []
    # Asleep again: a message wakes it at once.
    await _update(
        harness.session_factory,
        machine_id,
        state="stopped",
        desired_state="stopped",
        stop_reason="idle",
    )
    await _message(harness, controller_id, now + timedelta(minutes=1))
    again = await _machine(harness.session_factory, machine_id)
    assert again.desired_state == "running" and again.wake_held_at is None

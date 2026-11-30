"""On the database: a box start's enrolled stage and cluster steps, and the
box routes' refusals counted by fixed words."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.stores.hosted_machine_store import CloudMachineStore
from switch_core.gateway.cloud_controllers import ENROLLED_KEY, STEPS_KEY
from switch_core.observability.catalogue import (
    HOSTED_BOX_START_STEP_SECONDS,
    HOSTED_ROUTE_REFUSALS,
    HOSTED_START_SECONDS,
)
from switch_core.observability.hosted import START_STAGES
from switch_core.observability.metrics import MetricsRegistry
from tests.switch_core.gateway.test_box_ready_both_orders import (
    _box,
    _report,
    _state,
)
from tests.switch_core.gateway.test_box_start_timing import _click
from tests.switch_core.gateway.test_cloud_controller_machines import (
    HEADERS,
    _hosted_app,
    hosted_metrics,  # noqa: F401  (fixture)
)
from tests.switch_core.management.harness import Harness, add_member, build_harness

STEPS = {
    "scaled_to_pod_created": 0.4,
    "pod_created_to_scheduled": 1.5,
    "scheduled_to_initialized": 2.0,
    "initialized_to_started": 6.25,
    "started_to_ready": 3.0,
}


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


def _collect(registry: MetricsRegistry) -> dict[str, list[tuple[dict, float, int]]]:
    out: dict[str, list[tuple[dict, float, int]]] = {}
    for payload in registry.collect():
        for p in payload.numbers:
            out.setdefault(payload.name, []).append((dict(p.attributes), p.value, 1))
        for h in payload.histograms:
            out.setdefault(payload.name, []).append(
                (dict(h.attributes), h.total, h.count)
            )
    return out


async def _observe(box, revision: int, **extra) -> None:
    answer = await box.hosted.post(
        f"/hosted-controller/machines/{box.machine_id}/observation",
        headers=HEADERS,
        json={"state": "running", "revision": revision, **extra},
    )
    assert answer.status_code == 200, answer.text


@pytest.mark.usefixtures("hosted_v2_on")
async def test_a_first_start_has_its_enrolled_stage_and_its_cluster_steps_once(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        machine = await _state(harness, box)
        assert machine.heartbeat is not None
        assert machine.heartbeat[ENROLLED_KEY]["revision"] == machine.revision
        await _click(harness, box.machine_id, datetime.now(UTC) - timedelta(seconds=20))
        await _report(box, 1)
        await _observe(box, machine.revision, start_steps=STEPS)
        # Sent again (a lost answer): not counted twice.
        await _observe(box, machine.revision, start_steps=STEPS)
        ready = await _state(harness, box)
        assert ready.state == "ready"
        assert ready.heartbeat is not None
        assert ready.heartbeat[STEPS_KEY] == machine.revision
    found = _collect(hosted_metrics)
    steps = {
        attrs["step"]: (total, count)
        for attrs, total, count in found[HOSTED_BOX_START_STEP_SECONDS.name]
    }
    assert steps == {step: (seconds, 1) for step, seconds in STEPS.items()}
    assert {
        attrs["case"] for attrs, _, _ in found[HOSTED_BOX_START_STEP_SECONDS.name]
    } == {"first_start"}
    stages = {
        attrs["stage"]: total
        for attrs, total, _ in found[HOSTED_START_SECONDS.name]
        if attrs["case"] == "first_start"
    }
    assert "controller_enrolled" in stages
    parts = [
        stages[s]
        for s in START_STAGES
        if s in stages and s not in ("total", "since_box_request")
    ]
    assert abs(sum(parts) - stages["total"]) < 0.01


@pytest.mark.usefixtures("hosted_v2_on")
async def test_steps_for_another_revision_are_not_counted(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        old = (await _state(harness, box)).revision
        async with harness.session_factory() as session:
            machine = await CloudMachineStore().locked(session, box.machine_id)
            assert machine is not None
            machine.revision = old + 1
            await session.commit()
        await _observe(box, old, start_steps=STEPS)
    assert HOSTED_BOX_START_STEP_SECONDS.name not in _collect(hosted_metrics)


@pytest.mark.usefixtures("hosted_v2_on")
async def test_an_unknown_step_is_refused(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        machine = await _state(harness, box)
        answer = await box.hosted.post(
            f"/hosted-controller/machines/{box.machine_id}/observation",
            headers=HEADERS,
            json={
                "state": "running",
                "revision": machine.revision,
                "start_steps": {"pod_name": 1},
            },
        )
    assert answer.status_code == 422


@pytest.mark.usefixtures("hosted_v2_on")
async def test_refusals_on_the_box_routes_are_counted_by_fixed_words(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        revision = (await _state(harness, box)).revision
        lifecycle = f"/hosted-machines/{box.machine_id}/lifecycle"
        for body, status in (
            ({"action": "start", "revision": revision + 5}, 409),
            ({"action": "retry", "revision": revision}, 409),
        ):
            answer = await hosted.post(lifecycle, json=body)
            assert answer.status_code == status, answer.text
        missing = await hosted.post(
            "/hosted-machines/no-such-machine/lifecycle",
            json={"action": "stop", "revision": 1},
        )
        assert missing.status_code == 404
        unknown = await hosted.post(
            "/hosted-controller/machines/no-such-machine/observation",
            headers=HEADERS,
            json={"state": "running", "revision": 1},
        )
        assert unknown.status_code == 404
        async with harness.session_factory() as session:
            machine = await CloudMachineStore().locked(session, box.machine_id)
            assert machine is not None
            machine.desired_state = "deleted"
            await session.commit()
        deleted = await hosted.post(
            f"/hosted-controller/machines/{box.machine_id}/prepare", headers=HEADERS
        )
        assert deleted.status_code == 409
    refusals = sorted(
        (attrs["route"], attrs["reason"], value)
        for attrs, value, _ in _collect(hosted_metrics)[HOSTED_ROUTE_REFUSALS.name]
    )
    assert refusals == [
        ("observation", "not_found", 1.0),
        ("prepare", "deleted", 1.0),
        ("retry", "not_in_error", 1.0),
        ("start", "revision_mismatch", 1.0),
        ("stop", "not_found", 1.0),
    ]

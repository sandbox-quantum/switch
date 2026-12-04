"""Retry on a box whose start has stalled: past `STALLED_START`, the owner's
Retry starts it over now (what the sweep's connect timeout and the Retry after
it would do), rather than leave it to the 10-minute timeout. Refused, with
nothing changed, for a start under that age, a box waiting for room or still
being made, and anything that isn't a box still starting. Against Postgres,
with real agent management, apart from the pure cases."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CloudMachine
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import CloudMachineStore, workspace_on
from switch_core.db.tenant_lookup import tenants_of_cloud_machine
from switch_core.gateway.cloud_controllers import (
    ROOM_KEY,
    STALLED_START,
    START_KEY,
    box_starting,
    start_began,
    start_stalled,
    start_summary,
)
from switch_core.gateway.hosted_machines import _started_over_just_now
from switch_core.observability.catalogue import HOSTED_MACHINE_EVENTS
from switch_core.observability.metrics import MetricsRegistry
from switch_core.visibility.box_provision import (
    TTL,
    open_provision_machines,
    provision_open,
)
from tests.switch_core.gateway.test_box_missing import _app as _hosted_app
from tests.switch_core.gateway.test_box_missing import (
    _asked,
    _made,
    keyed_id_key,  # noqa: F401
)
from tests.switch_core.gateway.test_box_ready_both_orders import (
    Box,
    _box,
    _report,
    _running,
    _state,
)
from tests.switch_core.gateway.test_cloud_controller_machines import (
    _metric_points,
    hosted_metrics,  # noqa: F401  (fixture)
)
from tests.switch_core.management.harness import Harness, add_member, build_harness

T0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


def _machine(**values: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "backend": "box",
        "desired_state": "running",
        "state": "provisioning",
        "revision": 3,
        "first_ready_at": None,
        "updated_at": T0 - timedelta(hours=1),
        "heartbeat": {
            START_KEY: {"revision": 3, "case": "wake", "clicked_at": T0.isoformat()}
        },
    }
    return SimpleNamespace(**{**base, **values})


# ── the rule ──


def test_a_start_began_at_its_clock_at_this_revision_else_at_its_last_change() -> None:
    assert start_began(_machine()) == T0  # type: ignore[arg-type]
    stale = _machine(revision=4)
    assert start_began(stale) == stale.updated_at  # type: ignore[arg-type]
    garbled = _machine(heartbeat={START_KEY: {"revision": 3, "clicked_at": "soon"}})
    assert start_began(garbled) == garbled.updated_at  # type: ignore[arg-type]
    assert start_began(_machine(heartbeat=None)) == T0 - timedelta(hours=1)  # type: ignore[arg-type]


@pytest.mark.parametrize("state", ["queued", "provisioning"])
def test_a_box_still_starting_stalls_at_the_threshold(state: str) -> None:
    machine = _machine(state=state)
    assert not start_stalled(machine, T0 + STALLED_START - timedelta(seconds=1))  # type: ignore[arg-type]
    assert start_stalled(machine, T0 + STALLED_START)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "values",
    [
        {"state": "ready"},
        {"state": "error"},
        {"desired_state": "stopped"},
        {"backend": "vm"},
    ],
)
def test_only_a_box_wanted_running_and_still_starting_stalls(values: dict) -> None:
    assert not start_stalled(_machine(**values), T0 + timedelta(hours=1))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"state": "queued"},
        {"state": "ready"},
        {"state": "error"},
        {"desired_state": "stopped"},
        {"backend": "vm"},
    ],
)
@pytest.mark.parametrize(
    "ago", [timedelta(seconds=30), STALLED_START, timedelta(hours=1)]
)
def test_a_box_with_a_start_to_show_has_one_to_retry(
    values: dict, ago: timedelta
) -> None:
    """The summary shows a start exactly where Retry takes one: stalled, or
    just started over (a second click of the same Retry). Neither for a box
    not starting."""
    machine = _machine(**values)
    now = T0 + ago
    starting = box_starting(machine)  # type: ignore[arg-type]
    assert (start_summary(machine) is not None) == starting  # type: ignore[arg-type]
    stalled = start_stalled(machine, now)  # type: ignore[arg-type]
    just_now = _started_over_just_now(machine, now)  # type: ignore[arg-type]
    assert [stalled, just_now].count(True) == (1 if starting else 0)


# ── through the owner's route ──


async def _starting(harness: Harness, box: Box, ago: timedelta, **heartbeat) -> int:
    """The box still starting, its start begun `ago`; returns its revision."""
    async with harness.session_factory() as session:
        machine = await CloudMachineStore().locked(session, box.machine_id)
        assert machine is not None
        machine.state = "provisioning"
        machine.heartbeat = {
            **(machine.heartbeat or {}),
            START_KEY: {
                "revision": machine.revision,
                "case": "first_start",
                "clicked_at": (datetime.now(UTC) - ago).isoformat(),
            },
            **heartbeat,
        }
        await session.commit()
        return machine.revision


async def _retry(hosted: httpx.AsyncClient, box: Box, revision: int) -> httpx.Response:
    return await hosted.post(
        f"/hosted-machines/{box.machine_id}/lifecycle",
        json={"action": "retry", "revision": revision},
    )


def _restarts(registry: MetricsRegistry) -> float:
    return sum(
        value
        for attributes, value in _metric_points(registry, HOSTED_MACHINE_EVENTS.name)
        if attributes.get("event") == "requested"
        and attributes.get("reason") == "restarted"
    )


async def test_retry_on_a_stalled_start_starts_it_over_now(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        revision = await _starting(harness, box, STALLED_START + timedelta(seconds=5))
        retried_at = datetime.now(UTC)
        retried = await _retry(hosted, box, revision)
        assert retried.status_code == 200, retried.text
        summary = retried.json()["machine"]
        after = await _state(harness, box)
    assert (after.state, after.desired_state, after.error) == (
        "queued",
        "running",
        None,
    )
    assert after.revision == revision + 1
    assert after.running_observed_at is None
    # Its clock starts again, so the Console's "slow" starts again too.
    assert summary["revision"] == revision + 1
    assert datetime.fromisoformat(summary["start"]["since"]) >= retried_at - timedelta(
        seconds=1
    )
    assert _restarts(hosted_metrics) == 1


async def test_the_same_retry_again_changes_nothing_more(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        revision = await _starting(harness, box, STALLED_START + timedelta(seconds=5))
        first = await _retry(hosted, box, revision)
        assert first.status_code == 200, first.text
        again = await _retry(hosted, box, revision)
        assert again.status_code == 200, again.text
        assert again.json()["machine"]["revision"] == revision + 1
        # And a Retry at the new revision is too soon: one start over per
        # `STALLED_START`, however often it's pressed.
        soon = await _retry(hosted, box, revision + 1)
        assert soon.status_code == 409, soon.text
        assert "less than 2 minutes" in soon.json()["detail"]
        assert (await _state(harness, box)).revision == revision + 1


async def test_a_start_under_the_threshold_is_refused_unchanged(
    harness: Harness,
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        revision = await _starting(harness, box, timedelta(seconds=30))
        refused = await _retry(hosted, box, revision)
        assert refused.status_code == 409, refused.text
        assert "less than 2 minutes" in refused.json()["detail"]
        after = await _state(harness, box)
    assert (after.state, after.revision) == ("provisioning", revision)


async def test_a_box_waiting_for_room_is_refused_unchanged(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        machine = await _state(harness, box)
        revision = await _starting(
            harness,
            box,
            STALLED_START + timedelta(minutes=1),
            **{ROOM_KEY: {"revision": machine.revision, "since": "x"}},
        )
        refused = await _retry(hosted, box, revision)
        assert refused.status_code == 409, refused.text
        assert "waiting for room" in refused.json()["detail"]
        assert (await _state(harness, box)).revision == revision


async def test_a_box_still_being_made_is_refused_unchanged(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        await _asked(harness, box.machine_id)  # a provision, not answered yet
        revision = await _starting(harness, box, STALLED_START + timedelta(minutes=1))
        refused = await _retry(hosted, box, revision)
        assert refused.status_code == 409, refused.text
        assert "still being made" in refused.json()["detail"]
        assert (await _state(harness, box)).revision == revision


async def test_only_the_boxs_own_open_provision_holds_its_retry(
    harness: Harness,
) -> None:
    """Another machine's provision still open, or this box's own answered,
    doesn't hold the retry: `provision_open` reads this box's own only, and
    agrees with `open_provision_machines`, the sweep's full set."""
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        await _made(harness, box.machine_id)
        await _asked(harness, "another-machine")
        now = datetime.now(UTC)
        async with harness.session_factory() as session:
            assert not await provision_open(session, box.machine_id, now)
            assert await provision_open(session, "another-machine", now)
            assert not await provision_open(
                session, "another-machine", now + TTL + timedelta(seconds=1)
            )
            every = await open_provision_machines(session, now)
        assert "another-machine" in every and box.machine_id not in every
        revision = await _starting(harness, box, STALLED_START + timedelta(minutes=1))
        retried = await _retry(hosted, box, revision)
        assert retried.status_code == 200, retried.text
        assert (await _state(harness, box)).revision == revision + 1


async def test_a_ready_box_is_not_retried(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        await _report(box, 1)
        await _running(box)
        ready = await _state(harness, box)
        assert ready.state == "ready"
        refused = await _retry(hosted, box, ready.revision)
        assert refused.status_code == 409, refused.text
        assert "slow to start" in refused.json()["detail"]
        assert (await _state(harness, box)).revision == ready.revision


async def _summary(hosted: httpx.AsyncClient) -> dict:
    listed = await hosted.get("/hosted-machines")
    assert listed.status_code == 200, listed.text
    (machine,) = listed.json()["machines"]
    return dict(machine)


async def _up(harness: Harness, box: Box) -> CloudMachine:
    """The box ready, its start begun long enough ago for Console to call it
    slow if it still read as starting."""
    await _report(box, 1)
    await _running(box)
    async with harness.session_factory() as session:
        machine = await CloudMachineStore().locked(session, box.machine_id)
        assert machine is not None and machine.state == "ready"
        machine.heartbeat = {
            **(machine.heartbeat or {}),
            START_KEY: {
                "revision": machine.revision,
                "case": "first_start",
                "clicked_at": (
                    datetime.now(UTC) - STALLED_START - timedelta(minutes=1)
                ).isoformat(),
            },
        }
        await session.commit()
    return await _state(harness, box)


async def test_a_box_up_but_held_for_a_move_offers_no_retry(harness: Harness) -> None:
    """Up, but an operator's move keeps the agents on v1 until the copy is
    verified, so the workspace reads it as provisioning. It has no start for
    Console to offer Try again on, and Retry, which would restart the box
    under the copy, is refused."""
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        ready = await _up(harness, box)
        [tenant_id] = await tenants_of_cloud_machine(
            harness.session_factory, box.machine_id
        )
        async with tenant_session(harness.session_factory, tenant_id) as scoped:
            row = await workspace_on(scoped, box.machine_id)
            assert row is not None
            row.moving_from_controller_id = "v1-controller"
            await scoped.commit()
        summary = await _summary(hosted)
        assert (summary["state"], summary["start"]) == ("provisioning", None)
        refused = await _retry(hosted, box, ready.revision)
        assert refused.status_code == 409, refused.text
        after = await _state(harness, box)
    assert (after.state, after.revision) == ("ready", ready.revision)


async def test_a_box_up_whose_workspace_has_not_reported_offers_no_retry(
    harness: Harness,
) -> None:
    """Up, but this workspace's controller hasn't reported since, so the
    workspace reads it as provisioning (and in error after the connect
    timeout). The box's own start is over: no start, no Try again."""
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client)
        ready = await _up(harness, box)
        async with harness.session_factory() as session:
            machine = await CloudMachineStore().locked(session, box.machine_id)
            assert machine is not None
            machine.heartbeat = {**(machine.heartbeat or {}), "controllers": {}}
            await session.commit()
        summary = await _summary(hosted)
        assert (summary["state"], summary["start"]) == ("provisioning", None)
        refused = await _retry(hosted, box, ready.revision)
        assert refused.status_code == 409, refused.text
        after = await _state(harness, box)
    assert (after.state, after.revision) == ("ready", ready.revision)


async def test_a_starting_v1_machine_is_not_retried(harness: Harness) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with _hosted_app(harness, owner) as hosted, harness.client() as client:
        box = await _box(harness, owner, hosted, client, backend="vm")
        revision = await _starting(harness, box, STALLED_START + timedelta(minutes=1))
        refused = await _retry(hosted, box, revision)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == (
            "This machine isn't in error, so there is nothing to retry."
        )
        assert (await _state(harness, box)).revision == revision

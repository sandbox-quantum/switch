"""On the database: a box start's enrolled stage and cluster steps, and the
box routes' refusals counted by fixed words."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_replies import agent_replied, set_reply_observer
from switch_core.db.stores.hosted_machine_store import CloudMachineStore
from switch_core.gateway.cloud_controllers import (
    CODE_KEY,
    ENROLLED_KEY,
    START_KEY,
    STEPS_KEY,
    PendingFirstReplies,
    note_first_reply,
    wake_controller_machine,
)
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
from tests.switch_core.hosted_machine_helpers import place_managed_agent
from tests.switch_core.management.harness import (
    TENANT_ZERO_ID,
    Harness,
    add_member,
    build_harness,
)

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
    # The pod seeing its code is its own step now: Core gave the code at enrolment.
    assert "code_issued" in stages
    assert {attrs["from_pool"] for attrs, _, _ in found[HOSTED_START_SECONDS.name]} == {
        "no"
    }  # made from scratch, not a pool box
    parts = [
        stages[s]
        for s in START_STAGES
        if s in stages and s not in ("total", "since_box_request")
    ]
    assert abs(sum(parts) - stages["total"]) < 0.01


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
        # A box just starting: too soon to start it over.
        ("retry", "not_stalled", 1.0),
        ("start", "revision_mismatch", 1.0),
        ("stop", "not_found", 1.0),
    ]


async def test_the_first_reply_after_a_start_is_timed_once_and_logged_without_ids(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        machine = await _state(harness, box)
        await _click(harness, box.machine_id, datetime.now(UTC) - timedelta(seconds=20))
        await _report(box, 1)
        await _observe(box, machine.revision)
        assert (await _state(harness, box)).state == "ready"
    async with harness.session_factory() as session:
        agent = await place_managed_agent(
            session,
            owner_id=owner.id,
            controller_id=box.controller.controller_id,
            name="buddy",
        )
        await session.commit()
    _collect(hosted_metrics)  # the start's own readings, set aside
    caplog.set_level(logging.INFO, logger="switch_core.gateway.cloud_controllers")

    await note_first_reply(harness.session_factory, agent.agent_id, datetime.now(UTC))
    await note_first_reply(harness.session_factory, agent.agent_id, datetime.now(UTC))

    stages = {
        attrs["stage"]: (total, count)
        for attrs, total, count in _collect(hosted_metrics)[HOSTED_START_SECONDS.name]
    }
    assert set(stages) == {"first_reply", "reply_after_ready"}
    assert stages["first_reply"][1] == stages["reply_after_ready"][1] == 1  # once
    assert 19 <= stages["first_reply"][0] <= 120
    [line] = [
        r
        for r in caplog.records
        if getattr(r, "switch_fields", None)
        and r.switch_fields["switch"]["event"] == "hosted.box_first_reply"
    ]
    fields = line.switch_fields["switch"]
    assert fields["case"] == "first_start" and fields["from_pool"] == "no"
    assert set(fields) == {
        "event",
        "case",
        "from_pool",
        "first_reply_seconds",
        "reply_after_ready_seconds",
    }
    text = repr(fields) + line.getMessage()
    assert (
        box.machine_id not in text
        and agent.agent_id not in text
        and owner.id not in text
    )


async def _reply_stages(
    registry: MetricsRegistry,
) -> dict[str, tuple[float, int]]:
    return {
        attrs["stage"]: (total, count)
        for attrs, total, count in _collect(registry)[HOSTED_START_SECONDS.name]
    }


async def test_a_reply_to_a_message_is_timed_from_the_message_once(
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
        await _click(harness, box.machine_id, datetime.now(UTC) - timedelta(seconds=20))
        await _report(box, 1)
        await _observe(box, machine.revision)
    async with harness.session_factory() as session:
        agent = await place_managed_agent(
            session,
            owner_id=owner.id,
            controller_id=box.controller.controller_id,
            name="buddy",
        )
        await session.commit()
    counting = _CountingFactory(harness.session_factory)
    pending = PendingFirstReplies(counting)  # type: ignore[arg-type]
    pending._clock = lambda: 1000.0  # type: ignore[method-assign]
    _collect(hosted_metrics)

    # Written to ten minutes after ready, answered 8 s after that. Nothing
    # had refreshed the pending starts yet: this message does, and is kept.
    asked = datetime.now(UTC) + timedelta(minutes=10)
    await pending.addressed(TENANT_ZERO_ID, agent.agent_id, asked)
    assert pending.agents == {agent.agent_id}
    counting.opened = 0
    await pending.addressed(TENANT_ZERO_ID, "some-other-agent", datetime.now(UTC))
    await pending.addressed(
        TENANT_ZERO_ID, agent.agent_id, asked + timedelta(seconds=5)
    )
    assert counting.opened == 0  # no start pending, or a second message: memory
    replied = asked + timedelta(seconds=8)
    await note_first_reply(harness.session_factory, agent.agent_id, replied)
    await note_first_reply(harness.session_factory, agent.agent_id, replied)

    stages = await _reply_stages(hosted_metrics)
    assert set(stages) == {"first_reply", "reply_after_ready", "reply_after_message"}
    assert stages["reply_after_message"] == (8.0, 1)  # from the message, once
    assert stages["reply_after_ready"][0] >= 600


async def test_the_same_agents_next_start_keeps_and_times_its_first_message_too(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        await _click(harness, box.machine_id, datetime.now(UTC) - timedelta(seconds=20))
        await _report(box, 1)
        await _observe(box, (await _state(harness, box)).revision)
        async with harness.session_factory() as session:
            agent = await place_managed_agent(
                session,
                owner_id=owner.id,
                controller_id=box.controller.controller_id,
                name="buddy",
            )
            await session.commit()
        pending = PendingFirstReplies(harness.session_factory)
        pending._clock = lambda: 1000.0  # type: ignore[method-assign]
        asked = datetime.now(UTC) + timedelta(minutes=1)
        await pending.addressed(TENANT_ZERO_ID, agent.agent_id, asked)
        await pending.observe(agent.agent_id, asked + timedelta(seconds=8))
        assert (await _reply_stages(hosted_metrics))["reply_after_message"] == (8.0, 1)

        # Stopped and started again, with no refresh seeing it in between.
        async with harness.session_factory() as session:
            machine = await CloudMachineStore().locked(session, box.machine_id)
            assert machine is not None
            CloudMachineStore().stop(machine, "idle", datetime.now(UTC))
            await session.commit()
        woken = await hosted.post(
            f"/hosted-machines/{box.machine_id}/lifecycle",
            json={"action": "start", "revision": (await _state(harness, box)).revision},
        )
        assert woken.status_code == 200, woken.text
        await _report(box, 2)
        await _observe(box, (await _state(harness, box)).revision)
        assert (await _state(harness, box)).state == "ready"
        pending.starts_ready()

    again = datetime.now(UTC) + timedelta(minutes=2)
    await pending.addressed(TENANT_ZERO_ID, agent.agent_id, again)
    started = (await _state(harness, box)).heartbeat[START_KEY]
    assert started["messaged"] == {agent.agent_id: again.isoformat()}
    await pending.observe(agent.agent_id, again + timedelta(seconds=3))
    assert (await _reply_stages(hosted_metrics))["reply_after_message"] == (3.0, 1)


async def test_a_reply_to_a_message_sent_before_ready_is_timed_from_ready(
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
        clicked = datetime.now(UTC) - timedelta(seconds=20)
        await _click(harness, box.machine_id, clicked)
        async with harness.session_factory() as session:
            agent = await place_managed_agent(
                session,
                owner_id=owner.id,
                controller_id=box.controller.controller_id,
                name="buddy",
            )
            # A message to the agent while its box is still starting.
            woken = await wake_controller_machine(
                session,
                box.controller.controller_id,
                clicked + timedelta(seconds=1),
                "message",
                agent.agent_id,
            )
            assert woken is not None
            await session.commit()
        await _report(box, 1)
        await _observe(box, machine.revision)
    started = (await _state(harness, box)).heartbeat[START_KEY]
    assert set(started["messaged"]) == {agent.agent_id}
    _collect(hosted_metrics)

    replied = datetime.fromisoformat(started["ready_at"]) + timedelta(seconds=5)
    await note_first_reply(harness.session_factory, agent.agent_id, replied)

    stages = await _reply_stages(hosted_metrics)
    assert stages["reply_after_message"] == stages["reply_after_ready"] == (5.0, 1)


async def test_a_reply_nobody_asked_that_agent_for_has_no_message_to_be_timed_from(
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
        await _click(harness, box.machine_id, datetime.now(UTC) - timedelta(seconds=20))
        await _report(box, 1)
        await _observe(box, machine.revision)
    async with harness.session_factory() as session:
        greeter, asked = [
            await place_managed_agent(
                session,
                owner_id=owner.id,
                controller_id=box.controller.controller_id,
                name=name,
            )
            for name in ("greeter", "asked")
        ]
        await session.commit()
    pending = PendingFirstReplies(harness.session_factory)
    await pending.refresh(datetime.now(UTC))
    pending._clock = lambda: 1000.0  # type: ignore[method-assign]
    pending._refreshed = 1000.0
    _collect(hosted_metrics)

    # Somebody wrote to the other agent on the box; this one greets unasked.
    await pending.addressed(TENANT_ZERO_ID, asked.agent_id, datetime.now(UTC))
    await note_first_reply(harness.session_factory, greeter.agent_id, datetime.now(UTC))

    stages = await _reply_stages(hosted_metrics)
    assert set(stages) == {"first_reply", "reply_after_ready"}


async def test_an_agent_on_no_box_or_a_box_not_started_times_nothing(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)  # never ready
    async with harness.session_factory() as session:
        agent = await place_managed_agent(
            session,
            owner_id=owner.id,
            controller_id=box.controller.controller_id,
            name="buddy",
        )
        await session.commit()
    await note_first_reply(harness.session_factory, agent.agent_id, datetime.now(UTC))
    await note_first_reply(harness.session_factory, "no-such-agent", datetime.now(UTC))
    assert HOSTED_START_SECONDS.name not in _collect(hosted_metrics)


async def test_the_bridge_tells_the_observer_and_a_failing_one_never_reaches_the_agent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[str] = []

    async def observe(agent_id: str, _at: datetime) -> None:
        seen.append(agent_id)

    async def broken(_agent_id: str, _at: datetime) -> None:
        raise RuntimeError("boom")

    try:
        set_reply_observer(observe)
        await agent_replied("agent-1", datetime.now(UTC))
        set_reply_observer(broken)
        await agent_replied("agent-2", datetime.now(UTC))  # logged, not raised
    finally:
        set_reply_observer(None)
    assert seen == ["agent-1"]
    assert (
        "Could not time agent agent-2's reply for its box start (RuntimeError)"
        in caplog.text
    )


async def test_a_pool_boxs_wait_for_its_code_reads_as_box_running_after_code_issued(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    """Dev's claim 0: the code was given 5 s after the click, and the pod only
    saw it (and counted running) about 70 s later. A box's pod is ready only
    once its starter has the code, so that wait is `box_running` after
    `code_issued`, not anywhere else."""
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        now = datetime.now(UTC)
        async with harness.session_factory() as session:
            machine = await CloudMachineStore().locked(session, box.machine_id)
            assert machine is not None
            machine.heartbeat = {
                **(machine.heartbeat or {}),
                START_KEY: {
                    "revision": machine.revision,
                    "case": "first_start",
                    "clicked_at": (now - timedelta(seconds=80)).isoformat(),
                },
                CODE_KEY: {
                    "revision": machine.revision,
                    "at": (now - timedelta(seconds=75)).isoformat(),
                },
            }
            await session.commit()
        await _report(box, 1)
        await _observe(box, machine.revision)
    stages = {
        attrs["stage"]: total
        for attrs, total, _ in _collect(hosted_metrics)[HOSTED_START_SECONDS.name]
    }
    assert 4 <= stages["code_issued"] <= 6
    assert 70 <= stages["box_running"] <= 80


class _CountingFactory:
    """A session factory that counts the sessions it opens."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory
        self.opened = 0

    def __call__(self):
        self.opened += 1
        return self._factory()


async def test_an_ordinary_message_reads_nothing_and_the_first_reply_reads_once(
    harness: Harness,
    hosted_metrics: MetricsRegistry,  # noqa: F811
) -> None:
    """The lead's condition: no database read on every agent message. An
    agent with no start pending is answered from memory; one with a start
    pending is read once, timed, and then answered from memory too."""
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        machine = await _state(harness, box)
        await _click(harness, box.machine_id, datetime.now(UTC) - timedelta(seconds=20))
        await _report(box, 1)
        await _observe(box, machine.revision)
    async with harness.session_factory() as session:
        agent = await place_managed_agent(
            session,
            owner_id=owner.id,
            controller_id=box.controller.controller_id,
            name="buddy",
        )
        await session.commit()
    counting = _CountingFactory(harness.session_factory)
    pending = PendingFirstReplies(counting)  # type: ignore[arg-type]
    await pending.refresh(datetime.now(UTC))
    assert pending.agents == {agent.agent_id}
    clock = [1000.0]
    pending._clock = lambda: clock[0]  # type: ignore[method-assign]
    pending._refreshed = clock[0]  # just refreshed: no background read due
    _collect(hosted_metrics)

    counting.opened = 0
    await pending.observe("some-other-agent", datetime.now(UTC))
    assert counting.opened == 0  # not pending: memory only
    await pending.observe(agent.agent_id, datetime.now(UTC))
    first = counting.opened
    assert first >= 1  # the first reply: read and timed
    await pending.observe(agent.agent_id, datetime.now(UTC))
    assert counting.opened == first  # its second message: memory only
    stages = {
        attrs["stage"]
        for attrs, _, _ in _collect(hosted_metrics)[HOSTED_START_SECONDS.name]
    }
    assert stages == {"first_reply", "reply_after_ready"}
    # After the reply, a refresh no longer lists it.
    await pending.refresh(datetime.now(UTC))
    assert pending.agents == frozenset()


async def test_a_start_older_than_the_window_is_not_pending(
    harness: Harness,
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    async with (
        _hosted_app(harness.session_factory, owner) as hosted,
        harness.client() as client,
    ):
        box = await _box(harness, owner, hosted, client)
        machine = await _state(harness, box)
        await _click(harness, box.machine_id, datetime.now(UTC) - timedelta(seconds=20))
        await _report(box, 1)
        await _observe(box, machine.revision)
    async with harness.session_factory() as session:
        await place_managed_agent(
            session,
            owner_id=owner.id,
            controller_id=box.controller.controller_id,
            name="buddy",
        )
        await session.commit()
    pending = PendingFirstReplies(harness.session_factory)
    await pending.refresh(
        datetime.now(UTC) + PendingFirstReplies.WINDOW + timedelta(minutes=1)
    )
    assert pending.agents == frozenset()


async def test_a_refresh_runs_in_the_background_at_most_every_few_seconds(
    harness: Harness,
) -> None:
    counting = _CountingFactory(harness.session_factory)
    pending = PendingFirstReplies(counting)  # type: ignore[arg-type]
    clock = [0.0]
    pending._clock = lambda: clock[0]  # type: ignore[method-assign]
    await pending.observe(
        "a", datetime.now(UTC)
    )  # starts a refresh, doesn't wait for it
    assert pending._refreshing is not None
    await pending._refreshing
    opened = counting.opened
    clock[0] += 1
    await pending.observe("a", datetime.now(UTC))
    assert pending._refreshing.done() and counting.opened == opened  # not due yet
    pending.starts_ready()  # a start became ready here: due at once
    await pending.observe("a", datetime.now(UTC))
    await pending._refreshing
    assert counting.opened > opened

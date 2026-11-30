"""The kill switch and the breaker, through the router: while either holds
auto-route back, an auto-route room behaves as a follow-ups room, no decision
is requested and no "auto-route is unavailable" notice is posted; and each
untagged message is counted once by what happened to it
(`switch.decision.untagged`).

Messages are written as production writes them, through a process's router,
against a stub decision service (`test_decision_routing.DecisionService`).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from switch_core.db.models import TENANT_ZERO_ID
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.server_settings_store import AutoRouteSwitch
from switch_core.decision.gate import DecisionGate
from switch_core.observability.catalogue import DECISION_UNTAGGED
from tests.metric_readings import Readings, recording_metrics
from tests.switch_core.delivery.test_conversation_journeys import ON, Journey
from tests.switch_core.delivery.test_decision_routing import (
    DecisionService,
    _pending,
    _stop_waking,
    decision_records,
)
from tests.switch_core.delivery.world import World

OFF = AutoRouteSwitch(disabled=True, reason="provider incident", updated_at=None)
BACK_ON = AutoRouteSwitch(disabled=False, reason=None, updated_at=datetime.now(UTC))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def gate(clock: Clock) -> DecisionGate:
    return DecisionGate(breaker_failures=5, breaker_cooloff_seconds=300.0, clock=clock)


@pytest.fixture
def service() -> DecisionService:
    return DecisionService()


@pytest.fixture
async def room(world: World, service: DecisionService, gate: DecisionGate) -> Journey:
    journey = await Journey(
        world, ON, service.client(world.session_factory), decision_gate=gate
    ).start()
    reply = await journey.command("alice", "auto-route", "on", at=0)
    assert "Routing here is now **Auto-route**" in reply
    return journey


def _untagged(registry: object) -> dict[str, float]:
    readings = Readings(registry)  # type: ignore[arg-type]
    return {
        outcome: readings.total(DECISION_UNTAGGED.name, outcome=outcome)
        for outcome in (
            "decided",
            "follow_up",
            "one_to_one",
            "one_agent",
            "skipped_small_talk",
            "skipped_empty",
            "mentions_only",
            "gate_closed",
        )
        if readings.total(DECISION_UNTAGGED.name, outcome=outcome)
    }


class TestTheKillSwitch:
    async def test_off_asks_nobody_and_threads_follow_up_again(
        self, room: Journey, service: DecisionService, gate: DecisionGate
    ) -> None:
        answer = await room.post("helper", "It starts the stack", at=5)
        gate.apply_killswitch(OFF)

        told = await room.say("bob", "can someone check why the deploy failed?", at=10)
        in_thread = await room.say("alice", "why?", at=20, thread=answer)

        assert service.requests == []
        assert await room.reached(told) == set()
        # With auto-route on, thread follow-ups are off; held back, they are on.
        assert await room.reached(in_thread) == {"helper"}
        assert room.room_notices == []

    async def test_on_again_asks_again_without_the_room_changing_anything(
        self, room: Journey, service: DecisionService, gate: DecisionGate
    ) -> None:
        gate.apply_killswitch(OFF)
        await room.say("bob", "can someone check the deploy?", at=10)
        gate.apply_killswitch(BACK_ON)

        await room.say("bob", "can someone check the release notes?", at=20)

        assert [r["message"]["text"] for r in service.requests] == [
            "can someone check the release notes?"
        ]

    async def test_a_message_waiting_when_it_goes_off_is_not_asked_about(
        self,
        world: World,
        room: Journey,
        service: DecisionService,
        gate: DecisionGate,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _stop_waking(room)
        told = await room.say("bob", "can someone check the deploy?", at=10)
        gate.apply_killswitch(OFF)

        with caplog.at_level(logging.INFO):
            assert await room.process.router.decide_pending(TENANT_ZERO_ID) == 1

        assert service.requests == []
        assert await room.reached(told) == set()
        assert await _pending(world) == []
        [record] = decision_records(caplog)
        assert record["outcome"] == "unavailable"
        assert "the operator turned auto-route off" in caplog.text


class TestTheBreaker:
    @pytest.fixture
    def failing(self, service: DecisionService) -> DecisionService:
        service.status = 502
        return service

    async def _fail_five(self, room: Journey) -> None:
        for second in range(5):
            await room.say("bob", f"can someone check deploy {second}?", at=10 + second)

    async def test_five_failures_open_it_and_the_sixth_asks_nobody(
        self, room: Journey, failing: DecisionService, gate: DecisionGate
    ) -> None:
        await self._fail_five(room)
        assert gate.state == "open"
        assert len(failing.requests) == 5
        notices = list(room.room_notices)

        told = await room.say("bob", "is anyone around?", at=30)

        assert len(failing.requests) == 5
        assert await room.reached(told) == set()
        assert room.room_notices == notices

    async def test_the_failure_that_opens_it_posts_no_notice(
        self, world: World, failing: DecisionService, clock: Clock
    ) -> None:
        # A breaker that opens on the first failure: the room would otherwise
        # be told on that one (at most once an hour).
        gate = DecisionGate(
            breaker_failures=1, breaker_cooloff_seconds=300, clock=clock
        )
        room = await Journey(
            world, ON, failing.client(world.session_factory), decision_gate=gate
        ).start()
        await room.command("alice", "auto-route", "on", at=0)

        await room.say("bob", "can someone check the deploy?", at=10)
        await room.say("bob", "is anyone around?", at=20)

        assert gate.state == "open"
        assert len(failing.requests) == 1
        assert room.room_notices == []

    async def test_after_the_cool_off_one_answer_closes_it(
        self,
        room: Journey,
        failing: DecisionService,
        gate: DecisionGate,
        clock: Clock,
    ) -> None:
        await self._fail_five(room)
        clock.now += 300
        failing.status = 200
        failing.pick = "helper"

        told = await room.say("bob", "can someone check the deploy now?", at=40)

        assert gate.state == "closed"
        assert len(failing.requests) == 6
        assert await room.reached(told) == {"helper"}

    async def test_a_trial_that_fails_opens_it_again(
        self,
        room: Journey,
        failing: DecisionService,
        gate: DecisionGate,
        clock: Clock,
    ) -> None:
        await self._fail_five(room)
        clock.now += 300

        await room.say("bob", "can someone check the deploy now?", at=40)
        await room.say("bob", "anyone?", at=50)

        assert gate.state == "open"
        assert len(failing.requests) == 6

    async def test_a_workspace_endpoint_failing_does_not_count(
        self, world: World, room: Journey, service: DecisionService, gate: DecisionGate
    ) -> None:
        # Refused by the outbound policy, so every decision fails; the breaker
        # is about the server's decision service, not one workspace's.
        async with world.session_factory() as session:
            await DecisionSettingsStore().save(
                session,
                TENANT_ZERO_ID,
                backend="endpoint",
                endpoint="http://10.0.0.5:8230",
                api_key_encrypted=None,
                threshold=None,
            )
            await session.commit()

        await self._fail_five(room)
        await room.say("bob", "is anyone around?", at=30)

        assert gate.state == "closed"
        assert service.requests == []


class TestTheUntaggedCount:
    async def test_a_decided_message(
        self, room: Journey, service: DecisionService
    ) -> None:
        with recording_metrics() as registry:
            await room.say("bob", "can someone check the deploy?", at=10)

        assert _untagged(registry) == {"decided": 1}

    async def test_small_talk_is_skipped(self, room: Journey) -> None:
        with recording_metrics() as registry:
            await room.say("alice", "thanks!", at=10)

        assert _untagged(registry) == {"skipped_small_talk": 1}

    async def test_a_follow_up(self, room: Journey) -> None:
        await room.say("alice", "@helper what does just migrate do?", at=10)
        await room.post("helper", "It applies migrations", at=20)

        with recording_metrics() as registry:
            await room.say("alice", "and what does just down do?", at=40)

        assert _untagged(registry) == {"follow_up": 1}

    async def test_the_assigned_agent(self, room: Journey) -> None:
        await room.command("alice", "assign-agent", "@reviewer", at=5)

        with recording_metrics() as registry:
            await room.say("bob", "can someone check the deploy?", at=10)

        assert _untagged(registry) == {"one_agent": 1}

    async def test_one_to_one(self, world: World, room: Journey) -> None:
        await world.remove_agent("reviewer")
        await world.leave("bob")

        with recording_metrics() as registry:
            await room.say("alice", "can you check the deploy?", at=10)

        assert _untagged(registry) == {"one_to_one": 1}

    async def test_mentions_only(self, room: Journey) -> None:
        await room.say("alice", "@helper what does just migrate do?", at=10)
        await room.post("helper", "It applies migrations", at=20)
        await room.command("alice", "follow-ups", "off", at=30)

        with recording_metrics() as registry:
            await room.say("alice", "and what does just down do?", at=40)

        assert _untagged(registry) == {"mentions_only": 1}

    async def test_held_back_by_the_gate(
        self, room: Journey, gate: DecisionGate
    ) -> None:
        gate.apply_killswitch(OFF)

        with recording_metrics() as registry:
            await room.say("bob", "can someone check the deploy?", at=10)

        assert _untagged(registry) == {"gate_closed": 1}

    async def test_an_agents_message_is_not_counted(self, room: Journey) -> None:
        with recording_metrics() as registry:
            await room.say("helper", "Deploy finished, all green", at=10)

        assert _untagged(registry) == {}

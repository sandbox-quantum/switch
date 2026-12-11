"""The decision gate on its own: the breaker's states on a clock the test
moves, the kill switch as last read, and the gauges an operator alerts on."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from switch_core.db.stores.server_settings_store import AutoRouteSwitch
from switch_core.decision.gate import TRIAL_LEASE_SECONDS, DecisionGate
from switch_core.observability.catalogue import (
    DECISION_BREAKER_OPEN,
    DECISION_KILLSWITCH_OFF,
)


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


def _fail(gate: DecisionGate, times: int, reason: str = "timeout") -> None:
    for _ in range(times):
        gate.record_failure(reason)


def _gauges(gate: DecisionGate) -> dict[str, float]:
    return {reading.spec.name: reading.value for reading in gate.readings()}


OFF = AutoRouteSwitch(
    disabled=True, reason="provider incident", updated_at=datetime.now(UTC)
)
ON = AutoRouteSwitch(disabled=False, reason="resolved", updated_at=datetime.now(UTC))


class TestTheBreaker:
    def test_closed_it_allows_and_asks(self, gate: DecisionGate) -> None:
        assert gate.state == "closed"
        assert gate.allows_decisions()
        assert gate.may_ask()

    def test_four_failures_in_a_row_leave_it_closed(self, gate: DecisionGate) -> None:
        _fail(gate, 4)

        assert gate.state == "closed"
        assert gate.allows_decisions()

    def test_the_fifth_opens_it_and_says_why(
        self, gate: DecisionGate, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            _fail(gate, 4, "timeout")
            gate.record_failure("unreachable")

        assert gate.state == "open"
        assert not gate.allows_decisions()
        assert not gate.may_ask()
        [line] = [r.getMessage() for r in caplog.records if "opened" in r.getMessage()]
        assert "5 decisions in a row" in line
        assert "timeout, timeout, timeout, timeout, unreachable" in line

    def test_an_answer_between_failures_starts_the_count_again(
        self, gate: DecisionGate
    ) -> None:
        _fail(gate, 4)
        gate.record_success()
        _fail(gate, 4)

        assert gate.state == "closed"

    def test_the_threshold_comes_from_configuration(self, clock: Clock) -> None:
        gate = DecisionGate(breaker_failures=2, breaker_cooloff_seconds=60, clock=clock)

        _fail(gate, 2)

        assert gate.state == "open"

    def test_it_stays_open_for_the_cool_off(
        self, gate: DecisionGate, clock: Clock
    ) -> None:
        _fail(gate, 5)
        clock.now += 299

        assert gate.state == "open"
        assert not gate.allows_decisions()

    def test_a_late_failure_while_open_does_not_extend_it(
        self, gate: DecisionGate, clock: Clock
    ) -> None:
        _fail(gate, 5)
        clock.now += 200
        gate.record_failure("timeout")
        clock.now += 100

        assert gate.state == "half_open"

    def test_a_threshold_below_one_or_no_cool_off_is_refused(
        self, clock: Clock
    ) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            DecisionGate(breaker_failures=0, breaker_cooloff_seconds=60, clock=clock)
        with pytest.raises(ValueError, match="positive"):
            DecisionGate(breaker_failures=1, breaker_cooloff_seconds=0, clock=clock)


class TestHalfOpen:
    @pytest.fixture
    def half_open(self, gate: DecisionGate, clock: Clock) -> DecisionGate:
        _fail(gate, 5)
        clock.now += 300
        assert gate.state == "half_open"
        return gate

    def test_after_the_cool_off_one_trial_is_let_through(
        self, half_open: DecisionGate
    ) -> None:
        assert half_open.allows_decisions()
        assert half_open.may_ask()
        # The trial is out: nothing else until it reports back.
        assert not half_open.may_ask()
        assert not half_open.allows_decisions()

    def test_a_trial_that_succeeds_closes_it(
        self, half_open: DecisionGate, caplog: pytest.LogCaptureFixture
    ) -> None:
        half_open.may_ask()
        with caplog.at_level(logging.WARNING):
            half_open.record_success()

        assert half_open.state == "closed"
        assert half_open.allows_decisions() and half_open.may_ask()
        assert any("breaker closed" in r.getMessage() for r in caplog.records)

    def test_a_trial_that_fails_opens_it_for_another_cool_off(
        self, half_open: DecisionGate, clock: Clock
    ) -> None:
        half_open.may_ask()
        half_open.record_failure("timeout")

        assert half_open.state == "open"
        clock.now += 299
        assert half_open.state == "open"
        clock.now += 1
        assert half_open.state == "half_open"

    def test_a_trial_that_never_reports_back_is_given_up(
        self, half_open: DecisionGate, clock: Clock
    ) -> None:
        half_open.may_ask()
        clock.now += TRIAL_LEASE_SECONDS

        assert half_open.allows_decisions()
        assert half_open.may_ask()

    def test_the_refusal_says_which(self, half_open: DecisionGate) -> None:
        half_open.may_ask()

        assert "half-open" in half_open.refusal()


class TestTheKillSwitch:
    def test_off_refuses_whatever_the_breaker_says(self, gate: DecisionGate) -> None:
        gate.apply_killswitch(OFF)

        assert gate.killswitch_off
        assert not gate.allows_decisions()
        assert not gate.may_ask()
        assert gate.refusal() == (
            "the operator turned auto-route off (provider incident)"
        )

    def test_on_again_restores_it(self, gate: DecisionGate) -> None:
        gate.apply_killswitch(OFF)
        gate.apply_killswitch(ON)

        assert not gate.killswitch_off
        assert gate.allows_decisions()

    def test_each_change_is_logged_with_its_reason_and_a_repeat_is_not(
        self, gate: DecisionGate, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            gate.apply_killswitch(OFF)
            gate.apply_killswitch(OFF)
            gate.apply_killswitch(ON)

        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 2
        assert "turned off server-wide" in lines[0]
        assert "provider incident" in lines[0]
        assert "back on" in lines[1] and "resolved" in lines[1]


class TestTheGauges:
    def test_both_zero_when_all_is_well(self, gate: DecisionGate) -> None:
        assert _gauges(gate) == {
            DECISION_BREAKER_OPEN.name: 0.0,
            DECISION_KILLSWITCH_OFF.name: 0.0,
        }

    def test_open_and_half_open_read_one(
        self, gate: DecisionGate, clock: Clock
    ) -> None:
        _fail(gate, 5)
        assert _gauges(gate)[DECISION_BREAKER_OPEN.name] == 1.0
        clock.now += 300
        assert _gauges(gate)[DECISION_BREAKER_OPEN.name] == 1.0
        gate.may_ask()
        gate.record_success()
        assert _gauges(gate)[DECISION_BREAKER_OPEN.name] == 0.0

    def test_the_kill_switch_reads_one_while_off(self, gate: DecisionGate) -> None:
        gate.apply_killswitch(OFF)

        assert _gauges(gate)[DECISION_KILLSWITCH_OFF.name] == 1.0

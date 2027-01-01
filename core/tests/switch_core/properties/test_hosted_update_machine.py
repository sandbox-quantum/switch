"""Core never stops a box for an image update mid-turn.

The machine in `hosted_update_machine.py` keeps each box's turns as the truth
and lets Core learn of them only as it does, from messages and late
controller reports, and checks every stop the update sweep makes.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.hosted_update_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard

# The stacked critical-then-high case is pinned deterministically by the fixed
# scenario below; nightly searches 1,000 examples. Forty examples on a pull
# request reliably hit every `SHOULD_REACH` target while keeping PR CI bounded.
PR_EXAMPLES = 40


@pytest.mark.property("hosted.rollout-spares-running")
def test_core_never_stops_a_box_for_an_update_mid_turn(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema),
        settings=shard.of(
            settings(max_examples=max(settings().max_examples, PR_EXAMPLES))
        ),
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.rollout-spares-running")
def test_a_critical_stop_waits_for_a_turn_begun_since_the_last_report(
    postgres_schema: str,
) -> None:
    """A critical update, a minute past its deadline and well inside its
    grace. The box's controller reports no session; then a message starts a
    turn, which Core hears of only at the next report. The sweep must not
    stop the box: a message came since the report that said it was idle."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.an_update_is_published(severity="critical")
        machine.time_reaches_the_deadline(minutes=1)
        machine.the_controller_reports(pick=0)
        machine.a_message_arrives(pick=0)
        assert machine.boxes[0].turn
        machine.the_update_sweep_runs()
        assert COVERAGE["a stop waits for a turn"] == 1
        assert (
            machine.run(machine._machine(machine.boxes[0])).desired_state == "running"
        )
        stopped_before = COVERAGE["a quiet box is stopped for an update"]
        machine.the_controller_reports(pick=0)
        machine.a_turn_ends(pick=0)
        machine.the_controller_reports(pick=0)
        machine.the_update_sweep_runs()
        assert COVERAGE["a quiet box is stopped for an update"] == stopped_before + 1
        assert (
            machine.run(machine._machine(machine.boxes[0])).desired_state == "stopped"
        )
    finally:
        machine.teardown()


@pytest.mark.property("hosted.rollout-spares-running")
def test_a_box_still_missing_a_critical_update_is_handled_as_critical_after_a_newer_high_one(
    postgres_schema: str,
) -> None:
    """QA's sequence: a critical update, a sweep, a message, then a newer
    high one and a sweep. The box still misses the critical update, so it's
    handled as critical (the highest urgency among the updates it hasn't
    had): stopped once due, never mid-turn before the cut-in after its due."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.an_update_is_published(severity="critical")
        machine.the_update_sweep_runs()
        machine.a_message_arrives(pick=0)
        machine.an_update_is_published(severity="high")
        machine.the_update_sweep_runs()
        machine.the_scaler_catches_up()
        machine.a_message_arrives(pick=1)
        machine.the_controller_reports(pick=1)
        machine.the_update_sweep_runs()
        machine.time_reaches_the_deadline(minutes=20)
        machine.the_controller_reports(pick=1)
        machine.the_update_sweep_runs()
    finally:
        machine.teardown()

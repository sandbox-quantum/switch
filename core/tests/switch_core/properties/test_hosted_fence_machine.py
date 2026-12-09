"""Stale box scaler reports never move a machine forward.

The machine in `hosted_fence_machine.py` queues the scaler's reports with the
revision each read and delivers them late, out of order and repeatedly
between the owner's clicks, and checks each delivery against the machine as
it was just before.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.hosted_fence_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("hosted.state-fenced")
def test_stale_reports_never_move_a_machine_forward(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.state-fenced")
@pytest.mark.parametrize("error_code", [None, "box_missing"])
def test_a_stale_error_marks_a_stopped_box_failed_and_nothing_more(
    postgres_schema: str, error_code: str | None
) -> None:
    """A made box, stopped by its owner; the scaler reads it, reports an
    error, and the owner starts it before the report lands. A stale error
    still counts (the box was made, and is stopped, not starting), but it
    neither stops nor restarts anything; a stale `box_missing` doesn't count,
    as a missing box is judged at its own revision only."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.operator_works(fail=False)
        machine.scaler_reads(
            state="running", error_code=None, ahead=False, at_once=True
        )
        machine.owner_acts(action="stop")
        machine.scaler_reads(
            state="stopped", error_code=None, ahead=False, at_once=True
        )
        assert machine.run(machine._machine()).state == "stopped"
        machine.overtaken(state="error", error_code=error_code, action="start")
        after = machine.run(machine._machine())
        if error_code is None:
            assert COVERAGE["a stale error marks a made box failed"] == 1
            assert after.state == "error"
        else:
            assert COVERAGE["a stale error is ignored"] == 1
            assert after.state == "stopped"
        machine.revision_only_grows()
    finally:
        machine.teardown()

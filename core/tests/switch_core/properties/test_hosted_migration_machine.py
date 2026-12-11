"""A move to a box finishes or puts everything back.

The machine in `hosted_migration_machine.py` moves one person's v1 machine to
a box through every step, with rollbacks, retries, failed copies, two runs at
once, an operator that dies mid-step, and the person clicking start, and
checks after every step where the move may be and what it has left.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.hosted_migration_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("hosted.migration-all-or-back")
def test_a_move_finishes_or_puts_everything_back(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.migration-all-or-back")
def test_a_rollback_after_a_flip_that_died_gives_the_agent_back(
    postgres_schema: str,
) -> None:
    """The flip revokes the v1 controller and holds the agent on it, each
    workspace committing its own, then dies before its own commit: the move
    is still at its snapshot. Rolled back from there, the v1 machine starts
    again and its next controller takes the agent."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.operator_runs(copy="none", dies=None)
        machine.machine_converges()
        machine.the_move_holds()
        machine.operator_runs(copy="none", dies=None)
        machine.the_move_holds()
        machine.operator_runs(copy="none", dies=None)
        machine.the_move_holds()
        assert machine.step == "snapshot"
        machine.operator_runs(copy="none", dies="commit")
        machine.the_move_holds()
        assert machine.step == "snapshot"
        machine.operator_rolls_back(dies=None)
        machine.the_move_holds()
        assert machine.step == "rolled_back"
        machine.machine_converges()
        machine.machine_enrols()
        machine.the_move_holds()
        assert COVERAGE["the agent moves to a new controller"] == 1
    finally:
        machine.teardown()

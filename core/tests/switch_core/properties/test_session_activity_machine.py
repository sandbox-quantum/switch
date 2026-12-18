"""Session activity publisher lifecycle against `session_activity_machine.py`."""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.session_activity_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("session.activity-publisher-lifecycle")
def test_session_activity_publisher_preserves_invariants(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    current = settings()
    run_state_machine_as_test(
        machine_on(postgres_schema),
        settings=shard.of(
            settings(
                current,
                max_examples=min(10, current.max_examples),
                stateful_step_count=min(20, current.stateful_step_count),
            )
        ),
    )
    print(f"reached {dict(COVERAGE)}")
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("session.activity-publisher-lifecycle")
def test_turn_steps_shared_marks_approval_and_restart_sequence(
    postgres_schema: str,
) -> None:
    """Fixed scenario: step-by-step turn updates in place, shared working mark
    across two turns cleared only when the last ends, approval open/answer in
    place, and restart idempotency."""
    machine = machine_on(postgres_schema)()
    try:
        machine.start_turn(turn_id="turn-1", msg_idx=0)
        machine.report_tool_step(turn_id="turn-1")
        machine.start_turn(turn_id="turn-2", msg_idx=0)
        machine.posts_marks_and_db_match_model()

        # Finishing turn-1 must leave the shared working mark ON while turn-2 runs.
        machine.finish_turn(turn_id="turn-1", outcome="completed")
        machine.posts_marks_and_db_match_model()

        # Open and answer an approval request; check in-place redraw.
        machine.open_approval(req_id="req-1", turn_id="turn-2")
        machine.answer_approval(req_id="req-1")
        machine.posts_marks_and_db_match_model()

        # Restart publisher: ended turn-1 is not redrawn; running turn-2 stays live.
        machine.restart_publisher()
        machine.posts_marks_and_db_match_model()

        # Finishing turn-2 clears the shared working mark.
        machine.finish_turn(turn_id="turn-2", outcome="error")
        machine.posts_marks_and_db_match_model()
    finally:
        machine.teardown()

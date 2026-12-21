"""The box operator never moves a running box to a new image.

The machine in `hosted_rollout_machine.py` runs the real box scaler and two
real box operators on the fake cluster, cuts wakes and the other operator's
pass in between an operator's read and its image patch, and checks every
change to a box's images.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.hosted_rollout_machine import (
    BOXES,
    COVERAGE,
    SHOULD_REACH,
    TARGETS,
    HostedRollout,
    HostedRolloutWithCore,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("hosted.rollout-spares-running")
def test_the_operator_never_moves_a_running_box(shard: Shard) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(HostedRollout, settings=shard.of(settings()))
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.rollout-spares-running")
def test_the_operator_never_moves_a_running_box_with_a_core_that_answers(
    shard: Shard,
) -> None:
    """The same, with a Core that answers the operator's health question."""
    COVERAGE.clear()
    run_state_machine_as_test(HostedRolloutWithCore, settings=shard.of(settings()))
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.rollout-spares-running")
def test_a_wake_between_the_operator_s_read_and_its_patch_keeps_the_old_image() -> None:
    """A box asleep; the operator reads it at zero replicas, and before
    its patch Core wants the box running and the scaler scales it up. The patch
    carries the version read, so the cluster refuses it: the box wakes on the
    image it had, and is moved only once it sleeps again."""
    COVERAGE.clear()
    machine = HostedRollout()
    try:
        machine.a_wake_lands_before_the_next_image_patch(pick=0)
        machine.an_operator_passes(which=0)
        assert COVERAGE["a wake refuses an image patch read before it"] == 1
        assert all(c.namespace != BOXES[0] for c in machine.cluster.template_changes)
        machine.a_box_s_image_changes_only_at_zero_replicas()
        machine.the_kubelet_syncs(pick=0)
        machine.core_wants(pick=0, running=False)
        machine.the_scaler_passes()
        machine.time_passes(seconds=61)
        machine.an_operator_passes(which=0)
        [change] = [
            c for c in machine.cluster.template_changes if c.namespace == BOXES[0]
        ]
        assert change.after == (TARGETS[0], TARGETS[0])
        machine.a_box_s_image_changes_only_at_zero_replicas()
    finally:
        machine.teardown()

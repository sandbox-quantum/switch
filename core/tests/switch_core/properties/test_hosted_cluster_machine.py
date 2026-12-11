"""Core and the box services, on one cluster, keep every box its owner's.

The machine in `hosted_cluster_machine.py` runs the real box operator, reaper
and remover against Core's routes and a cluster in memory, with any of them
cutting into another's step, and checks the cluster against Core after every
step.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.hosted_cluster_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("hosted.one-live-box")
@pytest.mark.property("hosted.box-serves-its-owner")
@pytest.mark.property("hosted.reaper-spares-owned")
def test_core_and_the_box_services_keep_every_box_its_owners(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.reaper-spares-owned")
def test_a_bind_core_closes_before_its_owner_is_written_writes_nothing(
    postgres_schema: str,
) -> None:
    """The pool is filled and a person takes a pool box. The operator claims
    the bind, and Core times it out just before the operator asks to write
    the owner: Core retires the pool box for the reaper, so the operator
    must write nothing of the person's on it."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        # The operator says what it can make, the sweep asks for the pool,
        # and the operator makes it.
        machine.operator_runs(cut=None, other="sweep")
        machine.sweep()
        for _ in range(2):
            machine.operator_runs(cut=None, other="sweep")
        machine.a_live_box_is_its_owners()
        assert COVERAGE["a pool box is made"] >= 1
        machine.click(person="p0", workspace="ws-a")
        machine.operator_runs(cut="core:owner_writing", other="bind_times_out")
        assert COVERAGE["a bind times out mid-bind"] == 1
        machine.everyone_takes_a_turn(state="running", rounds=2)
        machine.nothing_relies_on_the_backstop()
        machine.a_live_box_is_its_owners()
        machine.what_core_counts_gone_is_gone()
    finally:
        machine.teardown()

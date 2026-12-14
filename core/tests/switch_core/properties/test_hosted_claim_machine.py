"""Core's hosted claims, warm pool and binds, through its own routes.

The machine in `hosted_claim_machine.py` has people click start in two
workspaces, alone or at once, while a box operator claims, reports and dies,
the scaler asks for codes, the sweep runs, time passes and the limits change,
and checks after every step that no one has two boxes in a workspace, no pool
box changes hands, no step adds a box past a limit, and no pool box gets a
code before its owner is written.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.hosted_claim_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("hosted.one-live-box")
@pytest.mark.property("hosted.capacity-bounded")
@pytest.mark.property("hosted.box-serves-its-owner")
def test_hosted_claims_keep_their_properties(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.capacity-bounded")
def test_a_refill_stops_at_the_launch_capacity(postgres_schema: str) -> None:
    """No pool, three live boxes, then the capacity lowered to three with a
    pool of one: the sweep's refill must ask for nothing, since a pool box
    counts towards the capacity as a person's box does."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.limits_change(capacity=10, per_workspace=0, per_person=0, pool=0)
        machine.sweep()
        machine.click(person="p0", workspace="ws-a")
        machine.click(person="p0", workspace="ws-b")
        machine.click(person="p1", workspace="ws-a")
        machine.capacity_bounded()
        assert machine.before.total == 3
        machine.limits_change(capacity=3, per_workspace=0, per_person=0, pool=1)
        machine.sweep()
        machine.capacity_bounded()
        machine.one_live_box()
        assert machine.before.total == 3
    finally:
        machine.teardown()

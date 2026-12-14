"""A deleted account keeps no box and no credential.

The machine in `hosted_deletion_machine.py` deletes a person with boxes in
two workspaces while they click, the operator binds, boxes enrol, the scaler
and the removal step work and the deleting process fails or dies, and checks
what is left when the deletion finishes.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.hosted_deletion_machine import (
    COVERAGE,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("hosted.deleted-account-leaves-no-box")
def test_a_deleted_account_keeps_no_box_and_no_credential(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("hosted.deleted-account-leaves-no-box")
@pytest.mark.parametrize("revoke", ["fails", "dies"])
def test_a_revoke_lost_to_a_crash_is_still_made(
    postgres_schema: str, revoke: str
) -> None:
    """A box enrolled; the first ask to delete wants it deleted and commits,
    then its revoke fails, or the process dies before making it. The asks
    that follow, the box stopped and its disk removed, still revoke it before
    the deletion finishes."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.click(workspace="ws-a")
        machine.operator_works(how="done")
        machine.boxes_enrol()
        assert machine.enrolled
        machine.deletion_asks(revoke=revoke)
        machine.scaler_reports_stopped()
        machine.removal_runs()
        machine.deletion_asks(revoke="ok")
        assert machine.finished
    finally:
        machine.teardown()

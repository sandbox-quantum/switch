"""Delivery, against the model in `properties/specs/delivery.qnt`.

The machine in `delivery_machine.py` drives the real router, event buffer and
Postgres through the steps the model has, in the order Hypothesis picks, and
checks the model's invariants against the database after each.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.delivery_machine import (
    COVERAGE,
    SHOULD_REACH,
    SHOULD_REACH_AT_SCALE,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("bus.room-seq-dense")
@pytest.mark.property("delivery.decided-at-write")
@pytest.mark.property("delivery.own-seq-contiguous")
@pytest.mark.property("delivery.addressed-exactly-once")
@pytest.mark.property("delivery.no-silent-loss")
@pytest.mark.property("delivery.no-events-after-leave")
def test_delivery_keeps_its_properties(postgres_schema: str, shard: Shard) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    # Reached by every run, a shard of the nightly search included.
    unreached = [what for what in SHOULD_REACH if COVERAGE[what] == 0]
    assert not unreached, (
        f"the run never reached {unreached}; it reached {dict(COVERAGE)}"
    )
    shard.reached(COVERAGE, SHOULD_REACH_AT_SCALE)


@pytest.mark.property("delivery.no-silent-loss")
def test_retention_does_not_skip_an_event_that_no_gap_names(
    postgres_schema: str,
) -> None:
    """Two transactions numbering events for one agent, one in each room, the
    one that began first numbering second because it waited for its room's lock.
    Retention at the older event's `created_at` must delete a prefix of the
    agent's numbers: with `created_at` set when the transaction began, it kept
    the lower number and deleted the higher, and a client resuming from before
    both was told about the higher one's room and moved past the lower one."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.begin_post(1, "r1", frozenset())
        machine.begin_post(2, "r1", frozenset({"alpha"}))
        machine.begin_post(3, "r2", frozenset({"alpha"}))
        machine.end_post(3, "commit")
        machine.end_post(1, "commit")
        machine.end_post(2, "commit")
        machine.expire_at(0)
        machine.read("alpha")
        machine.check_all()
    finally:
        machine.teardown()
    assert COVERAGE["a read reports a gap"] == 1


def test_numbering_continues_after_retention_deletes_the_newest_event(
    postgres_schema: str,
) -> None:
    """An agent's numbers come from its head row. Numbering from the highest
    stored event would hand a number out again once retention had deleted it."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.begin_post(1, "r1", frozenset({"alpha"}))
        machine.end_post(1, "commit")
        machine.expire_at(0)
        machine.begin_post(2, "r1", frozenset({"alpha"}))
        machine.end_post(2, "commit")
        machine.read("alpha")
        machine.check_all()
    finally:
        machine.teardown()


def test_event_is_not_stored_for_an_agent_that_left_after_the_decision(
    postgres_schema: str,
) -> None:
    """A transaction decides a row is for an agent, then waits for the agent's
    head row behind another room's transaction while the agent leaves the room.
    The event must not be stored once the agent has gone."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.begin_post(1, "r2", frozenset({"alpha"}))
        machine.begin_leave("alpha", "r1")
        machine.begin_post(2, "r1", frozenset({"alpha"}))
        machine.end_post(1, "commit")
        machine.settle()
        machine.end_post(2, "commit")
        machine.check_all()
    finally:
        machine.teardown()
    assert COVERAGE["a leave waits for a lock"] >= 1


@pytest.mark.parametrize("restricted_first", [True, False])
def test_a_row_decided_again_under_the_lock_uses_the_policy_then(
    postgres_schema: str, restricted_first: bool
) -> None:
    """A transaction decides a row for alpha, then waits for the room's lock.
    Meanwhile alpha's policy changes and beta joins the room, so the router
    decides the row again under the lock. Its events must follow one of the
    two decisions, whole."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.begin_leave("beta", "r1")
        machine.check_all()
        if not restricted_first:
            machine.set_policy("alpha", True)
        machine.begin_post(1, "r1", frozenset())
        machine.begin_post(2, "r1", frozenset({"alpha"}))
        machine.set_policy("alpha", restricted_first)
        machine.join("beta", "r1")
        machine.end_post(1, "commit")
        machine.end_post(2, "commit")
        machine.check_all()
    finally:
        machine.teardown()
    assert COVERAGE["a join lands while a post waits for the lock"] == 1


def test_a_row_is_not_for_an_agent_whose_policy_shuts_the_sender_out(
    postgres_schema: str,
) -> None:
    """A row naming two agents is for only the one whose policy lets the
    sender in, and opening the other's policy later does not make it theirs."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.set_policy("alpha", True)
        machine.begin_post(1, "r1", frozenset({"alpha", "beta"}))
        machine.end_post(1, "commit")
        machine.set_policy("alpha", False)
        machine.check_all()
        assert machine.rows["r1"][0].stored == {"beta"}
    finally:
        machine.teardown()


def test_joining_a_room_seeds_the_cursor_from_that_rooms_head(
    postgres_schema: str,
) -> None:
    """Joining r2 after messages landed in r1 must seed alpha's cursor for r2 at
    r2's head (1), not r1's head (3)."""
    from switch_core.db.models import TENANT_ZERO_ID
    from switch_core.db.session_scope import tenant_session
    from switch_core.db.stores.delivery_cursor_store import DeliveryCursorStore
    from switch_core.db.stores.room_store import RoomStore

    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.begin_leave("alpha", "r2")
        machine.settle()
        machine.begin_post(1, "r1", frozenset())
        machine.end_post(1, "commit")
        machine.begin_post(2, "r1", frozenset())
        machine.end_post(2, "commit")
        client_id = machine.agents["alpha"][1].id
        r2_id = machine.rooms["r2"].id

        async def _rejoin_and_read_cursor() -> dict[str, int]:
            async with tenant_session(machine.session_factory, TENANT_ZERO_ID) as s:
                await RoomStore().add_client(s, client_id, r2_id)
                await s.commit()
                return await DeliveryCursorStore().positions(s, client_id, [r2_id])

        assert machine.run(_rejoin_and_read_cursor()) == {r2_id: 1}
    finally:
        machine.teardown()

"""A WhatsApp-style group admits only the people Switch invited, against
`invitation_machine.py`.

One bridge on two processes sharing Postgres, its group joined by invitation
only: people added and taken out of the room from either process, requests
to join and leaves reaching either, invitations lapsing, and the holder lining
the room up with the group.
"""

from __future__ import annotations

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.invitation_machine import (
    COVERAGE,
    LIMIT,
    LINKED,
    LINKED_LATER,
    SHOULD_REACH,
    machine_on,
)
from tests.switch_core.properties.shards import Shard



@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_an_invite_only_group_admits_only_the_invited(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    shard.reached(COVERAGE, SHOULD_REACH)


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_someone_taken_out_after_joining_is_never_let_back_in(
    postgres_schema: str,
) -> None:
    """Joined, taken out from the quiet copy with the removal reported to the
    holder; asking again, and being added again, are both refused."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        holder = machine._holder()
        quiet = 1 - holder
        machine.add_to_room("ana", holder)
        machine.ask_to_join("ana", holder, quiet)
        machine.the_room_holds_the_invited_and_joined()
        machine.take_out("ana", quiet, holder)
        machine.the_room_holds_the_invited_and_joined()
        machine.ask_to_join("ana", quiet, quiet)
        machine.add_to_room("ana", holder)
        machine.the_room_holds_the_invited_and_joined()
        assert COVERAGE["a person taken out after joining turned away"] == 1
        assert COVERAGE["an invitation refused: taken out before"] == 1
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_a_lapsed_invitation_lets_nobody_in_and_the_line_up_takes_them_out(
    postgres_schema: str,
) -> None:
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        holder = machine._holder()
        machine.add_to_room("ben", 1 - holder)
        machine.add_to_room("cy", holder)
        machine.time_passes()
        machine.add_to_room("cy", holder)
        machine.time_passes()
        machine.ask_to_join("ben", 1 - holder, holder)
        machine.line_up()
        machine.the_room_holds_the_invited_and_joined()
        assert COVERAGE["a lapsed invitation turned away"] == 1
        assert COVERAGE["a lapsed invitee taken out by the line-up"] == 1
        assert COVERAGE["an invitee still waiting kept by the line-up"] == 1
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_a_leave_reaching_the_process_that_never_saw_them_empties_their_seat(
    postgres_schema: str,
) -> None:
    """Linked after both processes started, added and let in through one;
    their leave reaches the other, which never loaded them."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        holder = machine._holder()
        machine.add_to_room(LINKED_LATER, holder)
        machine.ask_to_join(LINKED_LATER, holder, holder)
        machine.leave(LINKED_LATER, 1 - holder)
        machine.the_room_holds_the_invited_and_joined()
        assert COVERAGE["a leave heard by the process that did not add them"] == 1
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_a_full_group_refuses_another_invitation(postgres_schema: str) -> None:
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        for name in LINKED[: LIMIT + 1]:
            machine.add_to_room(name, 0)
        machine.the_room_holds_the_invited_and_joined()
        assert COVERAGE["an invitation refused: the group is full"] == 1
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_leaving_on_their_own_is_not_taken_for_an_earlier_removal(
    postgres_schema: str,
) -> None:
    """Found by the nightly run. Taken out while only invited, then invited
    again, let in, and leaving on their own, heard by the process that took
    them out: the removal it expected for them, which never came since they
    were not in the group, must not be read into their leaving, or they could
    never be invited again."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.add_to_room("ana", 0)
        machine.take_out("ana", 0, 0)
        machine.add_to_room("ana", 1)
        machine.ask_to_join("ana", 0, 0)
        machine.leave("ana", 0)
        machine.add_to_room("ana", 0)
        machine.the_room_holds_the_invited_and_joined()
    finally:
        machine.teardown()

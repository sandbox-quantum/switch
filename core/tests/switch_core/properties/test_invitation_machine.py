"""A WhatsApp-style group admits only the people Switch invited, against
`invitation_machine.py`.

One bridge on two processes sharing Postgres, its group joined by invitation
only: people added and taken out of the room from either process, requests
to join and leaves reaching either, invitations lapsing, and the holder lining
the room up with the group.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from switch_core.room_service import RoomService
from tests.switch_core.properties.invitation_machine import (
    COVERAGE,
    LIMIT,
    LINKED,
    LINKED_LATER,
    PENDING,
    SHOULD_REACH,
    STRANGER,
    machine_on,
    platform_id,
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


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_two_added_at_once_for_the_last_place_are_not_both_let_in(
    postgres_schema: str,
) -> None:
    """Two people added through both processes at the same moment, with one
    place left in the group: one is invited, the other refused as the
    group is full, whichever goes first."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        for name in LINKED[: LIMIT - 1]:
            machine.add_to_room(name, 0)
        machine.add_two_at_once(LINKED[LIMIT - 1], LINKED[LIMIT], 0, 1)
        machine.the_room_holds_the_invited_and_joined()
        machine.the_group_never_overflows()
        assert COVERAGE["two added at once for the last place"] == 1
        assert COVERAGE["an invitation refused: the group is full"] == 1
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_someone_not_linked_is_not_invited_and_someone_joined_is_sent_nothing(
    postgres_schema: str,
) -> None:
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        machine.add_to_room(STRANGER, 0)
        machine.add_to_room("ana", 1)
        machine.ask_to_join("ana", 0, 1)
        machine.add_to_room("ana", 0)
        machine.the_room_holds_the_invited_and_joined()
        assert COVERAGE["an invitation refused: not linked"] == 1
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_someone_added_with_the_placeholder_after_the_group_was_made_is_sent_it(
    postgres_schema: str,
) -> None:
    """Added by a caller that read the room before it moved onto its group:
    the group is made, and everyone invited by then sent the way in, before
    this invitation is written. It is sent on the group, not the
    placeholder, where it would reach nobody."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        holder = machine._holder()
        room_id = machine.run(machine.pending_room("r1"))
        machine.run(machine.group_made(holder, "r1", "G2"))
        missed = machine.run(
            RoomService._add_users_to_channel(
                machine._core(1 - holder), room_id, f"{PENDING}r1", ["ana"]
            )
        )
        assert missed == []
        assert machine.platform.sent == [("G2", platform_id("ana"))]
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_people_added_while_their_group_is_made_are_each_sent_the_way_in_once(
    postgres_schema: str,
) -> None:
    """The group made and someone added at the same moment, on different
    processes, for one fresh room after another: each person is sent the
    way in exactly once, on the group, whichever comes first."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        for attempt in range(8):
            request, group = f"r{attempt}", f"G{attempt + 2}"
            made_on = attempt % 2
            room_id = machine.run(machine.pending_room(request))

            async def together(room_id: str = room_id, made_on: int = made_on) -> None:
                await asyncio.gather(
                    machine.group_made(made_on, request, group),
                    machine._room_service(1 - made_on).add_users_to_room(
                        room_id, ["ana", "ben"]
                    ),
                )

            machine.run(together())
            for name in ("ana", "ben"):
                sends = [
                    channel
                    for channel, person in machine.platform.sent
                    if person == platform_id(name) and channel == group
                ]
                assert sends == [group], (
                    f"{name}, added to room {attempt} while its group was made, "
                    f"was sent the way in {len(sends)} times on it"
                )
        assert {channel for channel, _ in machine.platform.sent} == {
            f"G{attempt + 2}" for attempt in range(8)
        }
    finally:
        machine.teardown()


@pytest.mark.property("bridge.invite-only-admits-the-invited")
def test_someone_added_between_the_move_and_its_read_is_sent_the_way_in_once(
    postgres_schema: str,
) -> None:
    """The room moves onto its group, and someone is added on the other
    process while the move is still reading who is waiting. The move holds
    the room's row until it has read them, so the invitation waits for it
    and sends the way in itself; read after the move let go, both would."""
    COVERAGE.clear()
    machine = machine_on(postgres_schema)()
    try:
        holder = machine._holder()
        room_id = machine.run(machine.pending_room("r1"))
        invitations = machine._core(holder)._invitations
        read_waiting = invitations.waiting_people
        adding: list[asyncio.Task[list[str]]] = []

        async def added_meanwhile(session: Any, room: str) -> Any:
            task = asyncio.create_task(
                machine._room_service(1 - holder).add_users_to_room(room_id, ["ana"])
            )
            adding.append(task)
            await asyncio.wait({task}, timeout=1.0)
            return await read_waiting(session, room)

        invitations.waiting_people = added_meanwhile  # type: ignore[method-assign]

        async def move_then_finish() -> list[str]:
            await machine.group_made(holder, "r1", "G2")
            return await adding[0]

        assert machine.run(move_then_finish()) == []
        assert machine.platform.sent == [("G2", platform_id("ana"))]
    finally:
        machine.teardown()

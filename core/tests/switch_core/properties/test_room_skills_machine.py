"""Skills on rooms against `room_skills_machine.py`: who gets which, and
that every change re-syncs the agents it changes things for."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.room_skills_machine import (
    COVERAGE,
    SHOULD_REACH,
    RoomSkillsMachine,
    machine_on,
)
from tests.switch_core.properties.shards import Shard


@pytest.mark.property("skills.room-skills-reach-whom-the-owner-may")
@pytest.mark.property("skills.room-skill-changes-resync-their-agents")
def test_room_skills_reach_whom_they_should_and_every_change_resyncs(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    print(f"reached {dict(COVERAGE)}")
    shard.reached(COVERAGE, SHOULD_REACH)


# ── Walks written out ────────────────────────────────────────────────────────
#
# Sequences the pull-request search reaches seldom, taken through the
# machine's own rules, so every answer is the model's; both invariants after
# every step.


@contextmanager
def a_world(url: str) -> Iterator[RoomSkillsMachine]:
    machine = machine_on(url)()
    machine.counting = False
    machine.nothing_yet()
    try:
        yield machine
    finally:
        machine.teardown()


def _then(machine: RoomSkillsMachine, rule: Callable[..., Any], *given: Any) -> Any:
    result = rule(*given)
    machine.each_agent_gets_what_the_model_says()
    machine.whoever_it_changed_for_was_resynced()
    return result


@pytest.mark.property("skills.room-skills-reach-whom-the-owner-may")
@pytest.mark.property("skills.room-skill-changes-resync-their-agents")
def test_a_shared_skill_reaches_an_agent_that_joins_and_the_switch_takes_it_back(
    postgres_schema: str,
) -> None:
    with a_world(postgres_schema) as world:
        alpha = _then(world, world.make_skill, "ada", "alpha")
        _then(world, world.share_or_unshare, alpha, True)
        _then(world, world.owner_puts_on_their_room, alpha, "ada-room")
        _then(world, world.join_or_leave, "grace-bot", "ada-room", True)
        assert world.model.gets("grace-bot") == {"ada-room": [alpha]}
        _then(world, world.sharing_switch, False)
        assert world.model.gets("grace-bot") == {}
        _then(world, world.sharing_switch, True)
        _then(world, world.share_or_unshare, alpha, False)
        assert world.model.gets("grace-bot") == {}
        assert world.model.gets("ada-bot") == {"ada-room": [alpha]}
        assert {
            "an agent joined a room with skills",
            "an agent sent a room skill another owner shared",
            "the sharing switch turned off with a shared room skill",
        } <= set(world.reached)


@pytest.mark.property("skills.room-skills-reach-whom-the-owner-may")
@pytest.mark.property("skills.room-skill-changes-resync-their-agents")
def test_a_rename_makes_two_of_one_name_and_each_owner_gets_their_own(
    postgres_schema: str,
) -> None:
    with a_world(postgres_schema) as world:
        graces = _then(world, world.make_skill, "grace", "alpha")
        _then(world, world.share_or_unshare, graces, True)
        adas = _then(world, world.make_skill, "ada", "beta")  # private
        _then(world, world.owner_puts_on_their_room, adas, "ada-room")
        _then(world, world.owner_puts_on_their_room, graces, "ada-room")
        _then(world, world.join_or_leave, "grace-bot", "ada-room", True)
        # Private again, it stays on the room but reaches only Grace's agent;
        # renamed, the room holds two skills called beta.
        _then(world, world.share_or_unshare, graces, False)
        _then(world, world.rename, graces, "beta")
        assert world.model.gets("ada-bot") == {"ada-room": [adas]}
        assert world.model.gets("grace-bot") == {"ada-room": [graces]}
        _then(world, world.delete, adas)
        assert world.model.gets("ada-bot") == {}
        _then(world, world.join_or_leave, "grace-bot", "ada-room", False)
        _then(world, world.take_off_room, "ada", "ada-room", graces)
        assert world.model.gets("ada-bot") == {}
        assert "two skills of one name on a room" in world.reached


@pytest.mark.property("skills.room-skills-reach-whom-the-owner-may")
@pytest.mark.property("skills.room-skill-changes-resync-their-agents")
def test_a_private_skill_whose_owner_isnt_in_the_room_comes_off_it(
    postgres_schema: str,
) -> None:
    """Grace's skill goes on Ada's room while shared. Made private, it comes
    off, since Grace takes no part in that room: shared again, it isn't back.
    The same when Grace's agent leaves the room, and when an agent of the
    skill's owner in the room is handed to someone else."""
    with a_world(postgres_schema) as world:
        graces = _then(world, world.make_skill, "grace", "alpha")
        _then(world, world.share_or_unshare, graces, True)
        _then(world, world.put_on_room, "ada", "ada-room", graces)
        _then(world, world.share_or_unshare, graces, False)
        _then(world, world.share_or_unshare, graces, True)
        assert world.model.gets("ada-bot") == {}

        _then(world, world.join_or_leave, "grace-bot", "ada-room", True)
        _then(world, world.put_on_room, "ada", "ada-room", graces)
        _then(world, world.share_or_unshare, graces, False)
        _then(world, world.join_or_leave, "grace-bot", "ada-room", False)
        _then(world, world.share_or_unshare, graces, True)
        assert world.model.gets("ada-bot") == {}

        # spare-bot is Ada's; Ada's private skill on Grace's room stays while
        # spare-bot is there, and comes off when spare-bot becomes Grace's.
        adas = _then(world, world.make_skill, "ada", "beta")
        _then(world, world.join_or_leave, "spare-bot", "grace-room", True)
        _then(world, world.share_or_unshare, adas, True)
        _then(world, world.put_on_room, "grace", "grace-room", adas)
        _then(world, world.share_or_unshare, adas, False)
        _then(world, world.transfer, "spare-bot")
        _then(world, world.share_or_unshare, adas, True)
        assert world.model.gets("grace-bot") == {}

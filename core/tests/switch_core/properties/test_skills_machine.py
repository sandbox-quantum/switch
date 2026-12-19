"""Whose skills are whose, and what an agent is delivered, against
`skills_machine.py`.

The search first, then walks written out by hand: each is a sequence the
search reaches seldom at the pull-request profile, taken step by step through
the machine's own rules, so every answer is the model's. The search reads every
door after every step that changed something. A walk compares the tables with
the model after every step, and reads every door where it says so and once at
its end.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test

from tests.switch_core.properties.shards import Shard
from tests.switch_core.properties.skills_machine import (
    ALICE,
    ALICE_IN_TWO,
    BOB,
    CAROL,
    COVERAGE,
    DANA,
    LIMIT,
    SHOULD_REACH,
    SkillsMachine,
    machine_on,
)


@pytest.mark.property("skills.private-to-owner")
@pytest.mark.property("skills.delivered-as-attached")
def test_skills_stay_their_owners_and_are_delivered_as_attached(
    postgres_schema: str, shard: Shard
) -> None:
    COVERAGE.clear()
    run_state_machine_as_test(
        machine_on(postgres_schema), settings=shard.of(settings())
    )
    print(f"reached {dict(COVERAGE)}")
    shard.reached(COVERAGE, SHOULD_REACH)


# ── Walks written out ────────────────────────────────────────────────────────


@contextmanager
def a_world(url: str) -> Iterator[SkillsMachine]:
    """The machine's two workspaces with no skill in them yet. Every door is
    read when the walk is over."""
    machine = machine_on(url)()
    # What the search reached is the search's to say.
    machine.counting = False
    try:
        yield machine
        machine.every_door_agrees_with_the_model()
    finally:
        machine.teardown()


def _then(machine: SkillsMachine, rule: Callable[..., Any], *given: Any) -> Any:
    """One step: the rule, then the tables. The doors are not read here: a
    skill's text is read through them, so a walk reads them itself before it
    writes over or deletes what a step wrote."""
    result = rule(*given)
    machine.the_rows_agree_with_the_model()
    return result


def _then_every_door(
    machine: SkillsMachine, rule: Callable[..., Any], *given: Any
) -> Any:
    """One step as the search takes it: the rule, then every door."""
    result = rule(*given)
    machine.every_door_agrees_with_the_model()
    return result


@pytest.mark.property("skills.private-to-owner")
def test_nothing_crosses_from_one_workspace_to_the_other(postgres_schema: str) -> None:
    """Alice is in both workspaces. Her skill and her agents in one are not
    there when she, or an agent of hers, acts in the other."""
    with a_world(postgres_schema) as world:
        near = _then(world, world.create, ALICE, "notes", ("notes.md",))
        _then(world, world.attach, ALICE, near, "alice-one")
        far = _then(world, world.create, ALICE_IN_TWO, "plans")
        _then(world, world.attach, ALICE_IN_TWO, far, "alice-far")

        for who, skill in ((ALICE_IN_TWO, near), (ALICE, far)):
            _then(world, world.read, who, skill)
            for change in ("body", "description", "files", "name"):
                _then(world, world.edit, who, skill, change, "rules")
            _then(world, world.reimport, who, skill)
            _then(world, world.delete, who, skill)
        # Her skill here on her agent there, and her skill there on her agent
        # here: neither the skill nor the agent is found.
        _then(world, world.attach, ALICE_IN_TWO, near, "alice-far")
        _then(world, world.attach, ALICE_IN_TWO, far, "alice-one")
        _then(world, world.attach, ALICE, far, "alice-one")
        _then(world, world.attach, ALICE, near, "alice-far")
        assert world.reached["a cross-workspace write refused"] == 16
        # Nor does someone who is only in the other workspace see it.
        _then(world, world.read, CAROL, near)
        _then(world, world.read, BOB, far)

        # Both of these agents may manage agents, and each names her agent in
        # the other workspace, by its name and by its id.
        for by_id in (False, True):
            for reach in (
                ("alice-far", "alice-one"),
                ("alice-far", "alice-two"),
                ("alice-one", "alice-far"),
            ):
                for name in ("notes", "plans"):
                    _then(world, world.agent_attaches, reach, name, by_id)
                    _then(world, world.agent_detaches, reach, name, by_id)
        assert world.reached["a cross-workspace tool call refused"] == 24
        # And on itself, each finds only its own workspace's skill.
        _then(world, world.agent_attaches, ("alice-far", None), "notes")
        _then(world, world.agent_detaches, ("alice-one", None), "plans")
        _then(world, world.agent_reads, "alice-far", "notes")
        _then(world, world.agent_reads, "alice-one", "plans")

        assert world.worn == {("alice-one", near), ("alice-far", far)}
        assert sorted(world.skills) == sorted([near, far])


@pytest.mark.property("skills.delivered-as-attached")
def test_a_deleted_skill_comes_off_every_agent_that_wore_it(
    postgres_schema: str,
) -> None:
    with a_world(postgres_schema) as world:
        notes = _then(world, world.create, ALICE, "notes", ("notes.md",))
        plans = _then(world, world.create, ALICE, "plans")
        for agent in ("alice-one", "alice-two"):
            _then(world, world.attach, ALICE, notes, agent)
        _then(world, world.attach, ALICE, plans, "alice-two")
        # Changed while worn: both agents are delivered the new text.
        _then_every_door(world, world.edit, ALICE, notes, "body")
        _then_every_door(
            world, world.reimport, ALICE, notes, True, True, ("steps/first.md",)
        )
        assert world.reached["a delivery after an edit"] == 4

        _then(world, world.delete, ALICE, notes)
        assert world.worn == {("alice-two", plans)}
        for agent in ("alice-one", "alice-two"):
            _then(world, world.agent_reads, agent, "notes")
        # The name is free again, and a new skill under it is worn by nobody.
        again = _then(world, world.create, ALICE, "notes")
        assert again != notes
        _then(world, world.agent_reads, "alice-one", "notes")
        _then(world, world.read, ALICE, notes)
        assert world.worn == {("alice-two", plans)}


@pytest.mark.property("skills.private-to-owner")
@pytest.mark.property("skills.delivered-as-attached")
def test_a_renamed_skill_is_worn_under_its_new_name(postgres_schema: str) -> None:
    """And its old name is free for another skill, up to the limit an agent
    may wear."""
    assert LIMIT == 2
    with a_world(postgres_schema) as world:
        first = _then(world, world.create, ALICE, "notes")
        _then(world, world.attach, ALICE, first, "alice-one")
        _then(world, world.edit, ALICE, first, "name", "plans")
        _then(world, world.agent_reads, "alice-one", "plans")
        _then(world, world.agent_reads, "alice-one", "notes")

        second = _then(world, world.create, ALICE, "notes")
        # Each name is taken now: by a new skill, by a rename either way, and
        # by a header that renames.
        _then(world, world.create, ALICE, "plans")
        _then(world, world.edit, ALICE, second, "name", "plans")
        _then(world, world.edit, ALICE, first, "name in the header", "notes")
        assert world.reached["a taken name refused"] == 3
        # Bob's skill of the same name is his own, and takes nothing of hers.
        bobs = _then(world, world.create, BOB, "plans")
        assert world.reached["a taken name refused"] == 3

        # Taken off and put back, it is worn under the new name.
        _then(world, world.detach, ALICE, first, "alice-one")
        _then(world, world.attach, ALICE, first, "alice-one")
        _then(world, world.agent_reads, "alice-one", "plans")
        _then(world, world.attach, ALICE, second, "alice-one")
        # A third is one over the limit, from the gateway and from a tool.
        third = _then(world, world.create, ALICE, "rules")
        _then(world, world.attach, ALICE, third, "alice-one")
        _then(world, world.agent_attaches, ("alice-one", None), "rules")
        _then(world, world.agent_attaches, ("alice-one", "alice-one"), "rules", True)
        assert world.reached["an attach refused at the limit"] == 3
        assert world.worn == {("alice-one", first), ("alice-one", second)}
        assert bobs in world.skills


@pytest.mark.property("skills.private-to-owner")
@pytest.mark.property("skills.delivered-as-attached")
def test_the_same_name_in_both_workspaces_is_two_skills(postgres_schema: str) -> None:
    """A tool finds a skill by its name. Alice's `notes` here, her `notes` in
    the other workspace and Bob's `notes` are three skills, and an agent's
    tools reach only its own owner's, in its own workspace."""
    with a_world(postgres_schema) as world:
        near = _then(world, world.create, ALICE, "notes")
        far = _then(world, world.create, ALICE_IN_TWO, "notes")
        bobs = _then(world, world.create, BOB, "notes")
        danas = _then(world, world.agent_saves, "dana-one", "notes")
        assert len({near, far, bobs, danas}) == 4

        for agent in ("alice-one", "alice-far", "bob-one", "dana-one"):
            _then(world, world.agent_attaches, (agent, None), "notes")
            _then(world, world.agent_reads, agent, "notes")
        assert world.worn == {
            ("alice-one", near),
            ("alice-far", far),
            ("bob-one", bobs),
            ("dana-one", danas),
        }
        # Saved by name from each, only that one changes; what each of the
        # others is delivered stays as it was.
        for agent in ("alice-far", "alice-one", "bob-one", "dana-one"):
            _then_every_door(
                world, world.agent_saves, agent, "notes", True, ("notes.md",)
            )
        assert sorted(world.skills) == sorted({near, far, bobs, danas})
        # The administrator's own list is hers alone, and so is what she can
        # open.
        for skill in (near, bobs):
            _then(world, world.read, DANA, skill)
            _then(world, world.edit, DANA, skill, "body")
            _then(world, world.delete, DANA, skill)
        assert world.reached["a foreign read refused"] == 2

        _then(world, world.agent_detaches, ("alice-far", None), "notes")
        _then(world, world.delete, ALICE, near)
        assert world.worn == {("bob-one", bobs), ("dana-one", danas)}
        assert sorted(world.skills) == sorted({far, bobs, danas})


@pytest.mark.property("skills.private-to-owner")
def test_an_agent_acts_on_its_owners_other_agent_only_with_leave(
    postgres_schema: str,
) -> None:
    """`alice-one` may manage agents and `alice-two` may not."""
    with a_world(postgres_schema) as world:
        notes = _then(world, world.create, ALICE, "notes")
        plans = _then(world, world.create, ALICE, "plans")
        _then(world, world.create, BOB, "notes")

        _then(world, world.agent_attaches, ("alice-one", "alice-two"), "notes")
        _then(world, world.agent_attaches, ("alice-one", "alice-two"), "plans", True)
        _then(world, world.agent_detaches, ("alice-one", "alice-two"), "plans", True)
        assert world.reached["a tool acting on another agent of the owner"] == 3
        assert world.worn == {("alice-two", notes)}
        # Bob's agent is not hers to name, whatever leave hers has.
        for by_id in (False, True):
            _then(world, world.agent_attaches, ("alice-one", "bob-one"), "notes", by_id)
            _then(world, world.agent_detaches, ("alice-one", "bob-one"), "notes", by_id)

        # Without leave, naming another agent is refused before anything is
        # looked up, and so is changing a skill another agent wears.
        _then(world, world.attach, ALICE, plans, "alice-one")
        for other in ("alice-one", "bob-one", "alice-far"):
            _then(world, world.agent_attaches, ("alice-two", other), "notes")
            _then(world, world.agent_detaches, ("alice-two", other), "plans", True)
        _then(world, world.agent_saves, "alice-two", "plans")
        # What only it wears, it may change; and the agent with leave may
        # change what the other wears.
        _then_every_door(world, world.agent_saves, "alice-two", "notes")
        _then(world, world.agent_saves, "alice-one", "notes")
        assert world.worn == {("alice-two", notes), ("alice-one", plans)}


@pytest.mark.property("skills.private-to-owner")
def test_a_skill_goes_only_on_an_agent_of_whoever_attaches_it(
    postgres_schema: str,
) -> None:
    """Bob and Alice are in one workspace. His own skill does not go on her
    agent, where its text would be instructions to it: he is told the agent is
    not his. Nor does the workspace administrator's."""
    with a_world(postgres_schema) as world:
        bobs = _then(world, world.create, BOB, "notes")
        danas = _then(world, world.create, DANA, "plans")
        for agent in ("alice-one", "alice-two"):
            _then(world, world.attach, BOB, bobs, agent)
            _then(world, world.attach, DANA, danas, agent)
        assert world.reached["an attach to someone else's agent refused"] == 4
        assert world.worn == set()
        # On his own agent it goes.
        _then(world, world.attach, BOB, bobs, "bob-one")
        assert world.worn == {("bob-one", bobs)}


@pytest.mark.property("skills.delivered-as-attached")
def test_a_deleted_agent_takes_its_attachments_and_nothing_else(
    postgres_schema: str,
) -> None:
    with a_world(postgres_schema) as world:
        notes = _then(world, world.create, ALICE, "notes", ("notes.md",))
        plans = _then(world, world.create, ALICE, "plans")
        bobs = _then(world, world.create, BOB, "notes")
        _then(world, world.attach, ALICE, notes, "alice-one")
        _then(world, world.attach, ALICE, plans, "alice-one")
        _then(world, world.attach, ALICE, notes, "alice-two")
        _then(world, world.attach, BOB, bobs, "bob-one")

        _then(world, world.delete_agent, "alice-one")
        assert world.reached["an agent deleted while it had skills"] == 1
        assert world.worn == {("alice-two", notes), ("bob-one", bobs)}
        assert sorted(world.skills) == sorted({notes, plans, bobs})

        # Nothing reaches it any more, from the gateway or from a tool,
        # its own or another agent's.
        _then(world, world.look_at, ALICE, "alice-one")
        _then(world, world.attach, ALICE, plans, "alice-one")
        _then(world, world.detach, ALICE, notes, "alice-one")
        _then(world, world.agent_saves, "alice-one", "rules")
        _then(world, world.agent_attaches, ("alice-one", None), "plans")
        _then(world, world.agent_detaches, ("alice-one", "alice-two"), "notes")
        _then(world, world.agent_reads, "alice-one", "notes")
        # Her skills are still hers to change and to attach elsewhere.
        _then(world, world.edit, ALICE, plans, "body")
        _then(world, world.attach, ALICE, plans, "alice-two")
        assert world.worn == {
            ("alice-two", notes),
            ("alice-two", plans),
            ("bob-one", bobs),
        }


@pytest.mark.property("skills.private-to-owner")
def test_an_agent_in_another_workspace_is_not_found(postgres_schema: str) -> None:
    """The pages that list an agent's skills and take one off find the agent
    only in the workspace acted in. Its owner acting in another workspace, and
    someone who is only in that other workspace, are both told it is not
    found, and nothing comes off it. Written out apart from the machine's
    model, which says the same."""
    with a_world(postgres_schema) as world:
        notes = world.create(ALICE, "notes")
        world.attach(ALICE, notes, "alice-one")
        agent = world.agent_ids["alice-one"]
        answers = {
            "her agent's skills, from the other workspace": world._as(
                ALICE_IN_TWO, "GET", f"/agents/{agent}/skills"
            ),
            "one taken off her agent, from the other workspace": world._as(
                ALICE_IN_TWO, "DELETE", f"/agents/{agent}/skills/{notes}"
            ),
            "someone else's agent in a workspace they are not in": world._as(
                CAROL, "GET", f"/agents/{agent}/skills"
            ),
            "one taken off it by someone in a workspace they are not in": world._as(
                CAROL, "DELETE", f"/agents/{agent}/skills/{notes}"
            ),
        }
        assert {
            what: (answer.status_code, answer.text) for what, answer in answers.items()
        } == dict.fromkeys(answers, (404, '{"detail":"Agent not found"}'))
        assert world.worn == {("alice-one", notes)}


@pytest.mark.property("skills.delivered-as-attached")
def test_agent_attaching_owners_multifile_skill_is_not_held_and_reattach_is_idempotent(
    postgres_schema: str,
) -> None:
    """An agent attaching its owner's own multi-file skill attaches straight
    away (not held for owner confirmation), re-attaching it reports
    `already_attached`, and reading the attached skill reports its
    controller's skill support."""
    with a_world(postgres_schema) as world:
        notes = _then(world, world.create, ALICE, "notes", ("notes.md",))
        _then(world, world.agent_attaches, ("alice-one", None), "notes")
        _then(world, world.agent_attaches, ("alice-one", None), "notes")
        _then(world, world.read, ALICE, notes)
        assert world.worn == {("alice-one", notes)}

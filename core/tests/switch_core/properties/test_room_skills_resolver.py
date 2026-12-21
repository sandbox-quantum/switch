"""Which of its rooms' skills one agent gets (`room_skills.resolve_room_skills`).

The rule is written out again here, apart from the code, as `_expected`, and
the resolver is held to it over generated agents: owners, the sharing switch,
the agent's own skills, and rooms whose skills share names, owners and ids,
kept copies among them, and counts small enough to be hit. Then the claims the rule exists for are checked on
their own, so an oracle that drifted with the code would still be caught:
nothing the owner may not use is sent, the agent's own name wins, names are
unique in a room, both counts hold, and a room is given whole or not at all.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from switch_core.room_skills import (
    RoomAttachments,
    RoomSkill,
    resolve_room_skills,
)
from switch_core.skill_limits import SkillLimits

_OWNERS = ["ada", "grace", "linus"]
_NAMES = ["review", "deploy", "switch", "notes", "triage"]
_T0 = datetime(2026, 12, 1, tzinfo=UTC)


@st.composite
def _skill_row(draw: st.DrawFn, skill_id: str) -> RoomSkill:
    name = draw(st.sampled_from(_NAMES))
    return RoomSkill(
        skill_id=skill_id,
        name=name,
        owner_id=draw(st.sampled_from(_OWNERS)),
        read_visibility=draw(st.sampled_from(["private", "public"])),
        kept_from_skill_id=draw(st.sampled_from([None, None, "orig"])),
        attached_at=_T0,
        wire={"name": name, "content": "# Steps\n"},
    )


@st.composite
def _rooms(draw: st.DrawFn) -> list[RoomAttachments]:
    # A skill id is one row whatever room it is on: draw the rows once.
    rows = {f"s{i}": draw(_skill_row(f"s{i}")) for i in range(draw(st.integers(0, 6)))}
    rooms = []
    for r in range(draw(st.integers(0, 4))):
        ids = draw(st.lists(st.sampled_from(sorted(rows) or ["none"]), max_size=4))
        skills = [
            RoomSkill(
                **{
                    **{f: getattr(rows[sid], f) for f in RoomSkill.__slots__},
                    "attached_at": _T0 + timedelta(minutes=draw(st.integers(0, 5))),
                }
            )
            for sid in dict.fromkeys(ids)
            if sid in rows
        ]
        rooms.append(
            RoomAttachments(
                room_id=f"r{r}",
                used_at=_T0 + timedelta(hours=draw(st.integers(0, 3))),
                skills=skills,
            )
        )
    return rooms


# Small enough to be hit.
_LIMITS = st.builds(
    lambda rooms, skills: SkillLimits(
        max_skills_per_room=1,
        max_skill_rooms_per_agent=rooms,
        max_room_skills_per_agent=skills,
    ),
    st.integers(1, 4),
    st.integers(1, 6),
)


def _may_use(skill: RoomSkill, owner: str | None, sharing_on: bool) -> bool:
    if owner is None:
        return False
    if skill.owner_id == owner:
        return sharing_on or skill.kept_from_skill_id is None
    # A kept copy is its holder's alone, shared or not (the database keeps
    # one private; the rule doesn't lean on that).
    return (
        sharing_on
        and skill.read_visibility == "public"
        and skill.kept_from_skill_id is None
    )


def _expected(
    owner: str | None,
    sharing_on: bool,
    own_names: set[str],
    own_ids: set[str],
    rooms: list[RoomAttachments],
    limits: SkillLimits,
) -> tuple[dict[str, list[str]], dict[tuple[str, str], str]]:
    status: dict[tuple[str, str], str] = {}
    sent: dict[str, list[str]] = {}
    distinct: set[str] = set()
    newest_first = sorted(rooms, key=lambda r: (-r.used_at.timestamp(), r.room_id))
    for room in newest_first:
        names: set[str] = set()
        chosen: list[str] = []
        for skill in sorted(room.skills, key=lambda s: (s.attached_at, s.skill_id)):
            key = (room.room_id, skill.skill_id)
            if not _may_use(skill, owner, sharing_on):
                status[key] = "owner_cannot_use"
            elif skill.skill_id in own_ids or skill.name in own_names | {"switch"}:
                status[key] = "own_skill_same_name"
            elif skill.name in names:
                status[key] = "room_skill_same_name"
            else:
                names.add(skill.name)
                chosen.append(skill.skill_id)
        if not chosen:
            continue
        fits = (
            len(sent) < limits.max_skill_rooms_per_agent
            and len(distinct | set(chosen)) <= limits.max_room_skills_per_agent
        )
        for skill_id in chosen:
            status[(room.room_id, skill_id)] = "sent" if fits else "over_count"
        if fits:
            sent[room.room_id] = chosen
            distinct |= set(chosen)
    return sent, status


@pytest.mark.property("skills.room-skills-reach-whom-the-owner-may")
@settings(max_examples=400, deadline=None)
@given(
    owner=st.sampled_from([*_OWNERS, None]),
    sharing_on=st.booleans(),
    own_names=st.sets(st.sampled_from(_NAMES), max_size=2),
    own_ids=st.sets(st.sampled_from([f"s{i}" for i in range(7)]), max_size=2),
    rooms=_rooms(),
    limits=_LIMITS,
)
def test_an_agent_gets_what_the_rule_says(
    owner: str | None,
    sharing_on: bool,
    own_names: set[str],
    own_ids: set[str],
    rooms: list[RoomAttachments],
    limits: SkillLimits,
) -> None:
    result = resolve_room_skills(
        owner_id=owner,
        sharing_on=sharing_on,
        own_skill_names=own_names,
        own_skill_ids=own_ids,
        rooms=rooms,
        limits=limits,
    )
    sent, status = _expected(owner, sharing_on, own_names, own_ids, rooms, limits)
    assert result.rooms == sent
    assert result.status == status

    by_id = {s.skill_id: s for room in rooms for s in room.skills}
    for ids in result.rooms.values():
        skills = [by_id[sid] for sid in ids]
        assert all(_may_use(s, owner, sharing_on) for s in skills)
        assert not {s.name for s in skills} & (own_names | {"switch"})
        assert not set(ids) & own_ids
        assert len({s.name for s in skills}) == len(skills)
    # Both counts hold, and a room is given whole or not at all.
    assert len(result.rooms) <= limits.max_skill_rooms_per_agent
    assert (
        len({sid for ids in result.rooms.values() for sid in ids})
        <= limits.max_room_skills_per_agent
    )
    for room in rooms:
        given = {
            v
            for (rid, _), v in result.status.items()
            if rid == room.room_id and v in ("sent", "over_count")
        }
        assert len(given) <= 1


@pytest.mark.property("skills.room-skills-reach-whom-the-owner-may")
@given(rooms=_rooms())
def test_a_device_that_cant_take_them_is_told_so(rooms: list[RoomAttachments]) -> None:
    def resolve(**kw: object) -> dict[tuple[str, str], str]:
        return dict(
            resolve_room_skills(
                owner_id="ada",
                sharing_on=True,
                own_skill_names=set(),
                own_skill_ids=set(),
                rooms=rooms,
                limits=SkillLimits(),
                **kw,  # type: ignore[arg-type]
            ).status
        )

    current = resolve()
    for delivery, word in (
        ("needs_update", "device_needs_update"),
        ("problem", "device_problem"),
        ("unmanaged", "index_only"),
    ):
        assert resolve(delivery=delivery) == {
            key: (word if value == "sent" else value) for key, value in current.items()
        }

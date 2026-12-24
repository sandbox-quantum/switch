"""Which of its rooms' skills one agent gets, and why not the rest.

A skill attached to a room (`room_user_skills`) is a pointer, not a grant. An
agent in the room gets it only if the agent's owner may use the skill
(`skill_access.can_read_skill`), the same rule as for the agent's own
attachments. `resolve_room_skills` is the one place that decides, room by
room, which of a room's skills an agent gets and why each other one is not.
The room's skills list, the agent's room skills and an agent's room index all
ask it, so what a person is told and what an agent gets can't drift apart.

For each of the agent's active rooms, and each skill on it (earliest attached
first):

1. a skill the agent's owner may not use is left out (`owner_cannot_use`);
2. a skill the agent already has, or one with a name it already has (its
   template's, one attached to it, `switch`), is left out: the agent's own
   wins (`own_skill_same_name`);
3. a second skill of the same name in the same room is left out: the earlier
   attachment wins (`room_skill_same_name`). Attaching refuses a second one,
   but renaming a skill can make one.

A skill the owner may use whose content the server can't load is
`skill_unavailable`.

Then the counts, which are never refused: the agent's active rooms are taken
most recently used first (`used_at`, then room id), and a room's skills are
given whole while the agent has skills from fewer than
`max_skill_rooms_per_agent` rooms and at most `max_room_skills_per_agent`
distinct room skills, and never more than the agent's skill index takes
beside its own skills (`SKILL_INDEX_MAX_SKILLS` in all); the rest are
`over_count`. An archived room gives
nothing and doesn't count (it isn't passed in).

Whatever is left is `sent`, unless the agent's device can't take room skills
(`device_needs_update`, `device_problem`) or Switch doesn't run the agent
(`index_only`: it can read them with `read_skill`, nothing is loaded for it).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from switch_core.skill_access import can_read_skill
from switch_core.skill_limits import SKILL_INDEX_MAX_SKILLS, SkillLimits

RoomSkillStatus = Literal[
    "sent",
    "over_count",
    "own_skill_same_name",
    "room_skill_same_name",
    "owner_cannot_use",
    "skill_unavailable",
    "device_needs_update",
    "device_problem",
    "index_only",
]

# How the agent's room skills reach it, which turns `sent` into what is true:
# `current` a device that takes room skills; `needs_update` one that doesn't
# yet; `problem` one that said it couldn't load them; `unmanaged` an agent
# Switch doesn't run, which reads them through `read_skill`.
Delivery = Literal["current", "needs_update", "problem", "unmanaged"]

_DELIVERY_STATUS: dict[Delivery, RoomSkillStatus] = {
    "current": "sent",
    "needs_update": "device_needs_update",
    "problem": "device_problem",
    "unmanaged": "index_only",
}

# Names no Library skill may take from an agent, whatever it has.
RESERVED_SKILL_NAMES = frozenset({"switch"})


@dataclass(frozen=True, slots=True)
class RoomSkill:
    """One skill attached to one room, as the resolver needs it.

    `wire` is the skill as this agent would receive it (`name`, `content`,
    `files`): its header already cut down when the agent's owner didn't write
    it. None when the owner may not use the skill (its content is never read
    for them) or the server can't load its content."""

    skill_id: str
    name: str
    owner_id: str
    read_visibility: str
    kept_from_skill_id: str | None
    attached_at: datetime
    wire: Mapping[str, Any] | None

    @property
    def is_kept_copy(self) -> bool:
        return self.kept_from_skill_id is not None


@dataclass(frozen=True, slots=True)
class RoomAttachments:
    """An active room the agent is in, with its skills. `used_at` is when the
    agent last connected to it, or else when the room was made: the most
    recently used rooms are served first."""

    room_id: str
    used_at: datetime
    skills: Sequence[RoomSkill]


@dataclass(slots=True)
class RoomSkillsResolution:
    """Each room's skills the agent gets, by id in attachment order, and a
    status for every (room, skill) looked at."""

    rooms: dict[str, list[str]] = field(default_factory=dict)
    status: dict[tuple[str, str], RoomSkillStatus] = field(default_factory=dict)
    #: Every room looked at, most recently used first.
    ranked: list[str] = field(default_factory=list)


def resolve_room_skills(
    *,
    owner_id: str | None,
    sharing_on: bool,
    own_skill_names: Collection[str],
    own_skill_ids: Collection[str],
    rooms: Sequence[RoomAttachments],
    limits: SkillLimits,
    delivery: Delivery = "current",
) -> RoomSkillsResolution:
    """Decide which of its rooms' skills one agent gets (module docstring).

    `own_skill_names` are the names of every skill the agent has of its own
    (its template's and the ones attached to it, as its assignment carries
    them); `own_skill_ids` the Library skills attached to it. An agent with no
    owner gets nothing.
    """
    result = RoomSkillsResolution()
    taken = set(own_skill_names) | RESERVED_SKILL_NAMES
    own_ids = set(own_skill_ids)
    sent_status = _DELIVERY_STATUS[delivery]
    distinct: set[str] = set()
    # Room skills share the agent's skill index with its own, which carries
    # at most SKILL_INDEX_MAX_SKILLS: past what its own leave, the
    # rest are over the count, as past the room-skill limit.
    room_skill_cap = min(
        limits.max_room_skills_per_agent,
        max(0, SKILL_INDEX_MAX_SKILLS - len(set(own_skill_names))),
    )
    ranked = sorted(rooms, key=lambda r: r.room_id)
    ranked.sort(key=lambda r: r.used_at, reverse=True)
    result.ranked = [room.room_id for room in ranked]
    for room in ranked:
        chosen: list[str] = []
        names_here: set[str] = set()
        for skill in sorted(room.skills, key=lambda s: (s.attached_at, s.skill_id)):
            key = (room.room_id, skill.skill_id)
            if owner_id is None or not can_read_skill(
                skill, owner_id, sharing_on=sharing_on
            ):
                result.status[key] = "owner_cannot_use"
            elif skill.wire is None:
                # The server can't load it (a missing file, a SKILL.md that
                # won't render): logged where it was read.
                result.status[key] = "skill_unavailable"
            elif skill.skill_id in own_ids or skill.name in taken:
                result.status[key] = "own_skill_same_name"
            elif skill.name in names_here:
                result.status[key] = "room_skill_same_name"
            else:
                names_here.add(skill.name)
                chosen.append(skill.skill_id)
        if not chosen:
            continue
        # Whole rooms, most recently used first, while both counts hold.
        fits = (
            len(result.rooms) < limits.max_skill_rooms_per_agent
            and len(distinct | set(chosen)) <= room_skill_cap
        )
        for skill_id in chosen:
            result.status[(room.room_id, skill_id)] = (
                sent_status if fits else "over_count"
            )
        if fits:
            result.rooms[room.room_id] = chosen
            distinct.update(chosen)
    return result

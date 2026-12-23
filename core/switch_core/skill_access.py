"""Who may read or change a Library skill.

One rule, shared by the gateway routes and the agent tools. The skill row must
have been loaded in the caller's workspace: the stores only ever read the
workspace the request is bound to, so "public" here means shared with the
people of that one workspace.

Operators get no extra reach: a skill, its scripts included, is its owner's.
That is why this does not go through the general authorization service.
"""

from __future__ import annotations

from typing import Protocol

from switch_core.db.models import Skill


class SkillAccessFacts(Protocol):
    """What the read rule looks at: satisfied by `Skill` and by a room
    attachment's summary (`room_skills.RoomSkill`)."""

    @property
    def owner_id(self) -> str: ...

    @property
    def read_visibility(self) -> str: ...

    @property
    def is_kept_copy(self) -> bool: ...


def can_read_skill(skill: SkillAccessFacts, user_id: str, *, sharing_on: bool) -> bool:
    """Whether `user_id` may use the skill: read it, attach it, have it
    delivered to an agent of theirs (the agent's owner is the user).

    Its owner, or anyone in the workspace once it is shared. A kept copy is
    private to the person who holds it, so only they read it.

    With the workspace's "Members can share skills" off (`sharing_on` False)
    only a person's own skills are left: not someone else's shared skill, and
    not a kept copy, which is someone else's content, frozen. Nothing is
    changed by it, so turning sharing back on restores both. Required, so no
    caller can leave it out by accident.
    """
    if skill.owner_id != user_id:
        return (
            sharing_on and skill.read_visibility == "public" and not skill.is_kept_copy
        )
    return sharing_on or not skill.is_kept_copy


def can_view_skill(
    skill: Skill, user_id: str, *, sharing_on: bool, is_admin: bool
) -> bool:
    """Whether `user_id` may look at the skill, on its page or in a list.

    Everyone who may use it (`can_read_skill`), and while sharing is off a
    workspace admin, who may still look at the shared skills the switch hides
    in order to remove them. Looking is all: attaching, duplicating and
    delivery go by `can_read_skill` alone, for admins too.
    """
    if can_read_skill(skill, user_id, sharing_on=sharing_on):
        return True
    return (
        is_admin
        and not sharing_on
        and skill.read_visibility == "public"
        and not skill.is_kept_copy
    )


def can_edit_skill(skill: Skill, user_id: str) -> bool:
    """Only the owner changes, shares or deletes a skill. A kept copy is a
    pinned version: not even its holder edits it."""
    return skill.owner_id == user_id and not skill.is_kept_copy

"""Who may read or change a Library skill.

One rule, shared by the gateway routes and the agent tools. The skill row must
have been loaded in the caller's workspace: the stores only ever read the
workspace the request is bound to, so "public" here means shared with the
people of that one workspace.

Operators get no extra reach: a skill, its scripts included, is its owner's.
That is why this does not go through the general authorization service.
"""

from __future__ import annotations

from switch_core.db.models import Skill


def can_read_skill(skill: Skill, user_id: str) -> bool:
    """Its owner, or anyone in the workspace once it is shared. A kept copy is
    private to the person who holds it, so only they read it."""
    return skill.owner_id == user_id or skill.read_visibility == "public"


def can_edit_skill(skill: Skill, user_id: str) -> bool:
    """Only the owner changes, shares or deletes a skill. A kept copy is a
    pinned version: not even its holder edits it."""
    return skill.owner_id == user_id and not skill.is_kept_copy

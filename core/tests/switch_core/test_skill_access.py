"""Unit tests for `switch_core.skill_access`."""

from __future__ import annotations

from switch_core.db.models import Skill
from switch_core.skill_access import can_edit_skill, can_read_skill, can_view_skill


def test_kept_copy_is_never_readable_or_viewable_by_other_users() -> None:
    kept = Skill(
        owner_id="ada",
        slug="postmortem",
        title="Postmortem",
        read_visibility="public",
        kept_from_skill_id="source-skill-id",
    )
    assert kept.is_kept_copy
    assert not can_read_skill(kept, "grace", sharing_on=True)
    assert not can_read_skill(kept, "grace", sharing_on=False)
    assert not can_view_skill(kept, "grace", sharing_on=True, is_admin=True)
    assert not can_view_skill(kept, "grace", sharing_on=False, is_admin=True)
    assert can_read_skill(kept, "ada", sharing_on=True)
    assert not can_read_skill(kept, "ada", sharing_on=False)
    assert not can_edit_skill(kept, "ada")


def test_shared_skill_is_readable_when_not_kept_copy() -> None:
    shared = Skill(
        owner_id="ada",
        slug="postmortem",
        title="Postmortem",
        read_visibility="public",
        kept_from_skill_id=None,
    )
    assert not shared.is_kept_copy
    assert can_read_skill(shared, "grace", sharing_on=True)
    assert not can_read_skill(shared, "grace", sharing_on=False)
    assert can_view_skill(shared, "grace", sharing_on=False, is_admin=True)
    assert not can_view_skill(shared, "grace", sharing_on=False, is_admin=False)
    assert can_read_skill(shared, "ada", sharing_on=True)
    assert can_read_skill(shared, "ada", sharing_on=False)
    assert can_edit_skill(shared, "ada")
    assert not can_edit_skill(shared, "grace")

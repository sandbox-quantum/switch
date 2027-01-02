"""Access rules for Library skills and kept copies."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from switch_core.db.models import Agent, Skill
from switch_core.skill_access import can_edit_skill, can_read_skill, can_view_skill
from switch_core.skills_service import SkillNotReadable, attach_skill_for_user
from switch_core.tenant_context import tenant_scope


def _skill(
    *,
    owner_id: str = "ada",
    read_visibility: str = "private",
    kept_from_skill_id: str | None = None,
) -> Skill:
    return Skill(
        id="skill-1",
        tenant_id="tenant-0",
        slug="postmortem",
        title="Postmortem",
        description="",
        owner_id=owner_id,
        read_visibility=read_visibility,
        kept_from_skill_id=kept_from_skill_id,
    )


def test_can_read_skill_rejects_other_users_kept_copy_even_when_public() -> None:
    kept_copy = _skill(
        owner_id="grace",
        read_visibility="public",
        kept_from_skill_id="source-skill-id",
    )
    assert kept_copy.is_kept_copy is True
    assert can_read_skill(kept_copy, "ada", sharing_on=True) is False
    assert can_read_skill(kept_copy, "ada", sharing_on=False) is False
    assert can_view_skill(kept_copy, "ada", sharing_on=True, is_admin=True) is False
    assert can_view_skill(kept_copy, "ada", sharing_on=False, is_admin=True) is False


def test_can_read_skill_allows_kept_copy_holder_only_while_sharing_on() -> None:
    kept_copy = _skill(
        owner_id="grace",
        read_visibility="private",
        kept_from_skill_id="source-skill-id",
    )
    assert can_read_skill(kept_copy, "grace", sharing_on=True) is True
    assert can_read_skill(kept_copy, "grace", sharing_on=False) is False
    assert can_edit_skill(kept_copy, "grace") is False


def test_can_read_skill_preserves_own_and_shared_skill_rules() -> None:
    own_private = _skill(owner_id="ada", read_visibility="private")
    shared = _skill(owner_id="ada", read_visibility="public")

    assert can_read_skill(own_private, "ada", sharing_on=True) is True
    assert can_read_skill(own_private, "ada", sharing_on=False) is True
    assert can_read_skill(own_private, "grace", sharing_on=True) is False
    assert can_edit_skill(own_private, "ada") is True

    assert can_read_skill(shared, "grace", sharing_on=True) is True
    assert can_read_skill(shared, "grace", sharing_on=False) is False
    assert can_view_skill(shared, "grace", sharing_on=False, is_admin=True) is True
    assert can_view_skill(shared, "grace", sharing_on=False, is_admin=False) is False


async def test_attach_skill_for_user_rejects_other_users_public_kept_copy() -> None:
    kept_copy = _skill(
        owner_id="grace",
        read_visibility="public",
        kept_from_skill_id="source-skill-id",
    )
    agent = Agent(id="agent-1", tenant_id="tenant-0", name="ada-bot", owner_id="ada")
    result = MagicMock()
    result.scalar_one_or_none.return_value = agent
    session = AsyncMock()
    session.execute = AsyncMock(return_value=result)
    store = MagicMock()
    store.sharing_on = AsyncMock(return_value=True)
    store.get = AsyncMock(return_value=kept_copy)

    with tenant_scope("tenant-0"):
        with pytest.raises(SkillNotReadable):
            await attach_skill_for_user(
                session,
                user_id="ada",
                agent_id=agent.id,
                skill_id=kept_copy.id,
                attached_by_kind="user",
                telemetry=None,
                store=store,
            )

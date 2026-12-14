"""Shared Library skill attachment rules and controller change notifications.

Used by gateway routes, agent MCP skill tools, and template runs so every path
enforces the same built-in name clash check, 16-skill cap, revision bump, and
controller nudge behaviour.
"""

from __future__ import annotations

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import Skill, require_tenant_id
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.skill_validation import MAX_SKILLS

_SKILL_STORE = SkillStore()
_DEFINITION_STORE = AgentDefinitionStore()


class SkillsChangeNotifier(Protocol):
    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]: ...

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None: ...


class SkillAttachConflictError(ValueError):
    """Raised when attaching a Library skill clashes with a built-in skill name."""


class SkillAttachLimitError(ValueError):
    """Raised when attaching a Library skill would exceed MAX_SKILLS."""


_skills_change_notifier: SkillsChangeNotifier | None = None


def set_skills_change_notifier(notifier: SkillsChangeNotifier | None) -> None:
    """Register the management-layer notifier for skill attachment/edit changes."""
    global _skills_change_notifier
    _skills_change_notifier = notifier


async def notify_agent_skills_changed(
    session: AsyncSession, agent_ids: list[str]
) -> dict[str, int]:
    """Bump managed agent definitions and controller revisions before commit."""
    if _skills_change_notifier is None or not agent_ids:
        return {}
    return await _skills_change_notifier.agent_skills_changed(
        session, require_tenant_id(), agent_ids
    )


def nudge_after_commit(
    revisions: dict[str, int], *, tenant_id: str | None = None
) -> None:
    if _skills_change_notifier is not None and revisions:
        _skills_change_notifier.nudge_controllers(
            tenant_id if tenant_id is not None else require_tenant_id(), revisions
        )


async def attach_skill_to_agent_checked(
    session: AsyncSession,
    agent_id: str,
    skill: Skill,
    *,
    store: SkillStore = _SKILL_STORE,
    definition_store: AgentDefinitionStore = _DEFINITION_STORE,
) -> bool:
    """Attach `skill` to `agent_id`, enforcing built-in name clash and MAX_SKILLS.

    Returns True when a new link was created, False when already attached.
    """
    existing = await store.list_agent_skills(session, agent_id)
    if any(s.id == skill.id for s in existing):
        return False

    def_row = await definition_store.get_for_agent(
        session, require_tenant_id(), agent_id
    )
    system_names = (
        {
            str(s.get("name") or "")
            for s in (def_row.definition.get("skills") or [])
            if isinstance(s, dict) and s.get("name")
        }
        if def_row is not None and isinstance(def_row.definition, dict)
        else set()
    )
    if skill.slug in system_names:
        raise SkillAttachConflictError(
            f"This agent already has a built-in skill named '{skill.slug}'"
        )
    combined_names = system_names | {s.slug for s in existing} | {skill.slug}
    if len(combined_names) > MAX_SKILLS:
        raise SkillAttachLimitError(
            f"An agent can have at most {MAX_SKILLS} skills total "
            "(including built-in template skills)"
        )
    return await store.attach_to_agent(session, agent_id, skill.id)

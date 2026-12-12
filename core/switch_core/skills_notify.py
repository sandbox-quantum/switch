"""Shared notification hook for managed agent skill changes.

Kept in a leaf module so both `gateway.skills` and `template_skills` can bump
agent definitions and nudge controllers without circular imports.
"""

from __future__ import annotations

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import require_tenant_id


class SkillsChangeNotifier(Protocol):
    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]: ...

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None: ...


_skills_change_notifier: SkillsChangeNotifier | None = None


def set_skills_change_notifier(notifier: SkillsChangeNotifier | None) -> None:
    """Register the management-layer notifier for skill attachment/edit changes."""
    global _skills_change_notifier
    _skills_change_notifier = notifier


async def notify_agent_skills_changed(
    session: AsyncSession, agent_ids: list[str]
) -> dict[str, int]:
    """Bump managed agent definitions + controller revisions before commit."""
    if _skills_change_notifier is None or not agent_ids:
        return {}
    return await _skills_change_notifier.agent_skills_changed(
        session, require_tenant_id(), agent_ids
    )


def nudge_after_commit(revisions: dict[str, int]) -> None:
    if _skills_change_notifier is not None and revisions:
        _skills_change_notifier.nudge_controllers(require_tenant_id(), revisions)

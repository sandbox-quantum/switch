"""Telling the machines that run agents that an agent's skills changed.

A change to what an agent is delivered (a skill attached or detached, its
content saved, its short name changed) has to do two things: raise the
revisions the agent's machine compares when it asks for its assignment, in
the same transaction as the change, and nudge the machine once that
transaction has committed. The management layer does both and registers
itself here, so the code that changes skills need not import it.
"""

from __future__ import annotations

from typing import Protocol

from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

_PENDING = "switch_skill_delivery_pending"


class SkillsChangeNotifier(Protocol):
    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]: ...

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None: ...


_notifier: SkillsChangeNotifier | None = None


def set_skills_change_notifier(notifier: SkillsChangeNotifier | None) -> None:
    """Register the management-layer notifier for skill attachment/edit changes."""
    global _notifier
    _notifier = notifier


async def notify_agent_skills_changed(
    session: AsyncSession, tenant_id: str, agent_ids: list[str]
) -> dict[str, int]:
    """Raise the revisions of ``agent_ids`` and their machines, before commit.

    Returns what to pass to ``nudge_controllers`` once the commit succeeds.
    """
    if _notifier is None or not agent_ids:
        return {}
    return await _notifier.agent_skills_changed(session, tenant_id, agent_ids)


def nudge_controllers(tenant_id: str, revisions: dict[str, int]) -> None:
    """Tell the machines about revisions that have been committed."""
    if _notifier is not None and revisions:
        _notifier.nudge_controllers(tenant_id, revisions)


async def restart_agents_on_commit(
    session: AsyncSession, tenant_id: str, agent_ids: list[str]
) -> None:
    """``notify_agent_skills_changed`` now, and the nudge when ``session``
    commits, for a caller that does not commit itself.

    Nothing is sent if the transaction rolls back.
    """
    revisions = await notify_agent_skills_changed(session, tenant_id, agent_ids)
    if not revisions:
        return
    sync = session.sync_session
    if _PENDING not in sync.info:
        sa_event.listen(sync, "after_commit", _on_commit)
        sa_event.listen(sync, "after_soft_rollback", _on_rollback)
    sync.info.setdefault(_PENDING, []).append((tenant_id, revisions))


def _on_commit(session: Session) -> None:
    # A savepoint's release fires this too; only the outermost commit counts.
    if session.in_nested_transaction():
        return
    pending = session.info.get(_PENDING)
    if not pending:
        return
    session.info[_PENDING] = []
    for tenant_id, revisions in pending:
        nudge_controllers(tenant_id, revisions)


def _on_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    # Only the whole transaction rolling back cancels the nudge.
    if previous_transaction.parent is None and session.info.get(_PENDING):
        session.info[_PENDING] = []

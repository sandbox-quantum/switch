"""Persistence for Library skills and their agent attachments."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from switch_core.db.models import Agent, Skill, agent_skills, require_tenant_id

_WITHOUT_BODIES = (
    defer(Skill.content, raiseload=True),
    defer(Skill.files, raiseload=True),
)


class SkillStore:
    async def create(self, session: AsyncSession, skill: Skill) -> Skill:
        session.add(skill)
        await session.flush()
        return skill

    async def get(self, session: AsyncSession, skill_id: str) -> Skill | None:
        return await session.get(Skill, skill_id, populate_existing=True)

    async def get_by_owner_slug(
        self, session: AsyncSession, owner_id: str, slug: str
    ) -> Skill | None:
        result = await session.execute(
            select(Skill).where(Skill.owner_id == owner_id, Skill.slug == slug)
        )
        return result.scalar_one_or_none()

    async def list_for_user(self, session: AsyncSession, user_id: str) -> list[Skill]:
        """List a user's private skills, ordered by slug."""
        result = await session.execute(
            select(Skill)
            .where(Skill.owner_id == user_id)
            .order_by(Skill.slug.asc())
            .options(*_WITHOUT_BODIES)
        )
        return list(result.scalars().all())

    async def update_fields(
        self,
        session: AsyncSession,
        skill_id: str,
        *,
        slug: str | None = None,
        title: str | None = None,
        description: str | None = None,
        content: str | None = None,
        files: dict[str, str] | None = None,
    ) -> Skill:
        skill = await session.get(Skill, skill_id, populate_existing=True)
        if skill is None:
            raise ValueError(f"Skill not found: {skill_id}")
        if slug is not None:
            skill.slug = slug
        if title is not None:
            skill.title = title
        if description is not None:
            skill.description = description
        if content is not None:
            skill.content = content
        if files is not None:
            skill.files = dict(files)
        skill.updated_at = datetime.now(UTC)
        await session.flush()
        await session.refresh(skill)
        return skill

    async def delete(self, session: AsyncSession, skill_id: str) -> list[str]:
        """Delete a skill and return the IDs of agents it was attached to."""
        rows = await session.execute(
            select(agent_skills.c.agent_id).where(agent_skills.c.skill_id == skill_id)
        )
        agent_ids = [row[0] for row in rows.all()]
        await session.execute(
            delete(agent_skills).where(agent_skills.c.skill_id == skill_id)
        )
        await session.execute(delete(Skill).where(Skill.id == skill_id))
        await session.flush()
        return agent_ids

    async def attach_to_agent(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        """Attach a skill to an agent. Returns True if newly attached."""
        stmt = (
            pg_insert(agent_skills)
            .values(
                tenant_id=require_tenant_id(),
                agent_id=agent_id,
                skill_id=skill_id,
            )
            .on_conflict_do_nothing(index_elements=["agent_id", "skill_id"])
        )
        result: CursorResult[object] = await session.execute(stmt)  # type: ignore[assignment]
        await session.flush()
        return (result.rowcount or 0) > 0

    async def detach_from_agent(
        self, session: AsyncSession, agent_id: str, skill_id: str
    ) -> bool:
        """Detach a skill from an agent. Returns True if it was attached."""
        result: CursorResult[object] = await session.execute(  # type: ignore[assignment]
            delete(agent_skills).where(
                agent_skills.c.agent_id == agent_id,
                agent_skills.c.skill_id == skill_id,
            )
        )
        await session.flush()
        return (result.rowcount or 0) > 0

    async def list_agent_skills(
        self, session: AsyncSession, agent_id: str
    ) -> list[Skill]:
        """Return Library skills attached to an agent, with content and files."""
        result = await session.execute(
            select(Skill)
            .join(agent_skills, agent_skills.c.skill_id == Skill.id)
            .where(agent_skills.c.agent_id == agent_id)
            .order_by(Skill.slug.asc())
        )
        return list(result.scalars().all())

    async def list_for_agents(
        self, session: AsyncSession, agent_ids: list[str]
    ) -> dict[str, list[Skill]]:
        """Batch-load Library skills attached to any of `agent_ids`, keyed by agent_id."""
        if not agent_ids:
            return {}
        result = await session.execute(
            select(agent_skills.c.agent_id, Skill)
            .join(Skill, agent_skills.c.skill_id == Skill.id)
            .where(agent_skills.c.agent_id.in_(agent_ids))
            .order_by(Skill.slug.asc())
        )
        grouped: dict[str, list[Skill]] = {}
        for agent_id, skill in result.all():
            grouped.setdefault(agent_id, []).append(skill)
        return grouped

    async def list_skill_agents(
        self, session: AsyncSession, skill_id: str
    ) -> list[Agent]:
        """Return agents that have this skill attached, ordered by name."""
        result = await session.execute(
            select(Agent)
            .join(agent_skills, agent_skills.c.agent_id == Agent.id)
            .where(agent_skills.c.skill_id == skill_id)
            .order_by(Agent.name.asc())
        )
        return list(result.scalars().all())

    async def attached_agent_counts(
        self, session: AsyncSession, skill_ids: list[str]
    ) -> dict[str, int]:
        if not skill_ids:
            return {}
        result = await session.execute(
            select(agent_skills.c.skill_id, func.count())
            .where(agent_skills.c.skill_id.in_(skill_ids))
            .group_by(agent_skills.c.skill_id)
        )
        return {row[0]: int(row[1]) for row in result.all()}

    async def file_counts(
        self, session: AsyncSession, skill_ids: list[str]
    ) -> dict[str, int]:
        """Total file count per skill (SKILL.md plus any extra files)."""
        if not skill_ids:
            return {}
        result = await session.execute(
            select(Skill.id, Skill.files).where(Skill.id.in_(skill_ids))
        )
        return {
            row[0]: 1 + (len(row[1]) if isinstance(row[1], dict) else 0)
            for row in result.all()
        }

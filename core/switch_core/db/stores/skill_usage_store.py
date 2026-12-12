"""Store for daily per-(skill, agent, route) Library skill load counts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import SkillUsageDaily, require_tenant_id

DELIVERY_ROUTES: frozenset[str] = frozenset(
    {"mcp_read_skill", "native_claude", "native_opencode"}
)


@dataclass(frozen=True, slots=True)
class SkillUsageStats:
    """Aggregated 30-day load count and latest load timestamp."""

    load_count: int
    last_used_at: datetime | None


class SkillUsageStore:
    """Atomic daily upserts and batched 30-day usage queries for Library skills."""

    async def record_load(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        skill_id: str,
        agent_id: str,
        delivery_route: str,
        used_at: datetime | None = None,
    ) -> None:
        if delivery_route not in DELIVERY_ROUTES:
            raise ValueError(f"Unknown skill delivery route: {delivery_route!r}")
        ts = (used_at or datetime.now(UTC)).astimezone(UTC)
        usage_date = ts.date()
        stmt = pg_insert(SkillUsageDaily).values(
            tenant_id=tenant_id,
            skill_id=skill_id,
            agent_id=agent_id,
            usage_date=usage_date,
            delivery_route=delivery_route,
            load_count=1,
            last_used_at=ts,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                SkillUsageDaily.tenant_id,
                SkillUsageDaily.skill_id,
                SkillUsageDaily.agent_id,
                SkillUsageDaily.usage_date,
                SkillUsageDaily.delivery_route,
            ],
            set_={
                "load_count": SkillUsageDaily.load_count + 1,
                "last_used_at": func.greatest(
                    SkillUsageDaily.last_used_at, stmt.excluded.last_used_at
                ),
            },
        )
        await session.execute(stmt)

    async def usage_for_skills(
        self,
        session: AsyncSession,
        skill_ids: Sequence[str],
        *,
        days: int = 30,
        now: datetime | None = None,
    ) -> dict[str, SkillUsageStats]:
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        today = (now or datetime.now(UTC)).astimezone(UTC).date()
        cutoff = today - timedelta(days=days - 1)
        rows = (
            await session.execute(
                select(
                    SkillUsageDaily.skill_id,
                    func.coalesce(func.sum(SkillUsageDaily.load_count), 0),
                    func.max(SkillUsageDaily.last_used_at),
                )
                .where(
                    SkillUsageDaily.tenant_id == tenant_id,
                    SkillUsageDaily.skill_id.in_(list(skill_ids)),
                    SkillUsageDaily.usage_date >= cutoff,
                    SkillUsageDaily.usage_date <= today,
                )
                .group_by(SkillUsageDaily.skill_id)
            )
        ).all()
        return {
            skill_id: SkillUsageStats(load_count=int(total), last_used_at=last_at)
            for skill_id, total, last_at in rows
        }

    async def usage_for_skill_by_agent(
        self,
        session: AsyncSession,
        skill_id: str,
        *,
        days: int = 30,
        now: datetime | None = None,
    ) -> dict[str, SkillUsageStats]:
        tenant_id = require_tenant_id()
        today = (now or datetime.now(UTC)).astimezone(UTC).date()
        cutoff = today - timedelta(days=days - 1)
        rows = (
            await session.execute(
                select(
                    SkillUsageDaily.agent_id,
                    func.coalesce(func.sum(SkillUsageDaily.load_count), 0),
                    func.max(SkillUsageDaily.last_used_at),
                )
                .where(
                    SkillUsageDaily.tenant_id == tenant_id,
                    SkillUsageDaily.skill_id == skill_id,
                    SkillUsageDaily.usage_date >= cutoff,
                    SkillUsageDaily.usage_date <= today,
                )
                .group_by(SkillUsageDaily.agent_id)
            )
        ).all()
        return {
            agent_id: SkillUsageStats(load_count=int(total), last_used_at=last_at)
            for agent_id, total, last_at in rows
        }

    async def usage_for_agent_skills(
        self,
        session: AsyncSession,
        agent_id: str,
        skill_ids: Sequence[str],
        *,
        days: int = 30,
        now: datetime | None = None,
    ) -> dict[str, SkillUsageStats]:
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        today = (now or datetime.now(UTC)).astimezone(UTC).date()
        cutoff = today - timedelta(days=days - 1)
        rows = (
            await session.execute(
                select(
                    SkillUsageDaily.skill_id,
                    func.coalesce(func.sum(SkillUsageDaily.load_count), 0),
                    func.max(SkillUsageDaily.last_used_at),
                )
                .where(
                    SkillUsageDaily.tenant_id == tenant_id,
                    SkillUsageDaily.agent_id == agent_id,
                    SkillUsageDaily.skill_id.in_(list(skill_ids)),
                    SkillUsageDaily.usage_date >= cutoff,
                    SkillUsageDaily.usage_date <= today,
                )
                .group_by(SkillUsageDaily.skill_id)
            )
        ).all()
        return {
            skill_id: SkillUsageStats(load_count=int(total), last_used_at=last_at)
            for skill_id, total, last_at in rows
        }

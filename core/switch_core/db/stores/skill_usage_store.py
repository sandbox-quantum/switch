"""Persistence for daily Library skill load rollups."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import SkillUsageDaily, require_tenant_id

DEFAULT_USAGE_WINDOW_DAYS = 30
VALID_DELIVERY_ROUTES = frozenset(
    {"mcp_read_skill", "native_claude", "native_opencode"}
)


@dataclass(frozen=True, slots=True)
class SkillUsageSummary:
    """Aggregated skill loads over a rolling window."""

    usage_30d_count: int = 0
    last_used_at: datetime | None = None


def _window_cutoff(
    days: int = DEFAULT_USAGE_WINDOW_DAYS, *, now: datetime | None = None
) -> date:
    """Inclusive UTC start date for a rolling ``days``-day window (today counts as day 1)."""
    reference = (now or datetime.now(UTC)).astimezone(UTC).date()
    return reference - timedelta(days=max(days - 1, 0))


class SkillUsageStore:
    """Atomic daily rollups and rolling-window queries for ``skill_usage_daily``."""

    async def record_load(
        self,
        session: AsyncSession,
        *,
        skill_id: str,
        agent_id: str,
        delivery_route: str,
        occurred_at: datetime | None = None,
    ) -> None:
        if delivery_route not in VALID_DELIVERY_ROUTES:
            raise ValueError(f"Unsupported delivery_route: {delivery_route!r}")
        tenant_id = require_tenant_id()
        ts = (occurred_at or datetime.now(UTC)).astimezone(UTC)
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
                "tenant_id",
                "skill_id",
                "agent_id",
                "usage_date",
                "delivery_route",
            ],
            set_={
                "load_count": SkillUsageDaily.load_count + 1,
                "last_used_at": func.greatest(
                    SkillUsageDaily.last_used_at, stmt.excluded.last_used_at
                ),
            },
        )
        await session.execute(stmt)
        await session.flush()

    async def summarize_for_skills(
        self,
        session: AsyncSession,
        skill_ids: list[str],
        *,
        days: int = DEFAULT_USAGE_WINDOW_DAYS,
        now: datetime | None = None,
    ) -> dict[str, SkillUsageSummary]:
        """Batch 30-day load totals and latest load timestamp per skill."""
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        cutoff = _window_cutoff(days, now=now)
        result = await session.execute(
            select(
                SkillUsageDaily.skill_id,
                func.coalesce(func.sum(SkillUsageDaily.load_count), 0),
                func.max(SkillUsageDaily.last_used_at),
            )
            .where(
                SkillUsageDaily.tenant_id == tenant_id,
                SkillUsageDaily.skill_id.in_(skill_ids),
                SkillUsageDaily.usage_date >= cutoff,
            )
            .group_by(SkillUsageDaily.skill_id)
        )
        return {
            row[0]: SkillUsageSummary(
                usage_30d_count=int(row[1]),
                last_used_at=row[2],
            )
            for row in result.all()
        }

    async def summarize_for_skill_by_agent(
        self,
        session: AsyncSession,
        skill_id: str,
        *,
        days: int = DEFAULT_USAGE_WINDOW_DAYS,
        now: datetime | None = None,
    ) -> dict[str, SkillUsageSummary]:
        """Batch 30-day load totals and latest load timestamp per agent for one skill."""
        tenant_id = require_tenant_id()
        cutoff = _window_cutoff(days, now=now)
        result = await session.execute(
            select(
                SkillUsageDaily.agent_id,
                func.coalesce(func.sum(SkillUsageDaily.load_count), 0),
                func.max(SkillUsageDaily.last_used_at),
            )
            .where(
                SkillUsageDaily.tenant_id == tenant_id,
                SkillUsageDaily.skill_id == skill_id,
                SkillUsageDaily.usage_date >= cutoff,
            )
            .group_by(SkillUsageDaily.agent_id)
        )
        return {
            row[0]: SkillUsageSummary(
                usage_30d_count=int(row[1]),
                last_used_at=row[2],
            )
            for row in result.all()
        }

    async def summarize_for_agent_skills(
        self,
        session: AsyncSession,
        agent_id: str,
        skill_ids: list[str],
        *,
        days: int = DEFAULT_USAGE_WINDOW_DAYS,
        now: datetime | None = None,
    ) -> dict[str, SkillUsageSummary]:
        """Batch 30-day load totals and latest load timestamp per skill for one agent."""
        if not skill_ids:
            return {}
        tenant_id = require_tenant_id()
        cutoff = _window_cutoff(days, now=now)
        result = await session.execute(
            select(
                SkillUsageDaily.skill_id,
                func.coalesce(func.sum(SkillUsageDaily.load_count), 0),
                func.max(SkillUsageDaily.last_used_at),
            )
            .where(
                SkillUsageDaily.tenant_id == tenant_id,
                SkillUsageDaily.agent_id == agent_id,
                SkillUsageDaily.skill_id.in_(skill_ids),
                SkillUsageDaily.usage_date >= cutoff,
            )
            .group_by(SkillUsageDaily.skill_id)
        )
        return {
            row[0]: SkillUsageSummary(
                usage_30d_count=int(row[1]),
                last_used_at=row[2],
            )
            for row in result.all()
        }

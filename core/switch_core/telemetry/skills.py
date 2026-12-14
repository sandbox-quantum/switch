"""Server-side skill load recording (daily rollups + Amplitude telemetry).

Skill loads are recorded in a separate short transaction after the triggering
read or session-activity write has already succeeded. Recording failures are
logged and swallowed so analytics never break an agent's skill read or session
activity report.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, AgentDefinition
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.skill_usage_store import SkillUsageStore
from switch_core.providers.registry import agent_providers
from switch_core.telemetry.catalogue import KNOWN_RUNTIMES
from switch_core.telemetry.service import emit_safely
from switch_core.telemetry.snapshot import normalise_known_agent_type

if TYPE_CHECKING:
    from switch_core.telemetry import TelemetryService

logger = logging.getLogger(__name__)

_SKILL_STORE = SkillStore()
_USAGE_STORE = SkillUsageStore()

_NATIVE_ROUTES_BY_PROVIDER: dict[str, str] = {
    "claude": "native_claude",
    "claude-code": "native_claude",
    "opencode": "native_opencode",
}


_PROVIDER_TO_RUNTIME: dict[str, str] = {
    p.id: p.known_agent_type for p in agent_providers()
}


def _normalise_provider(raw_provider: str | None, agent_metadata: dict | None) -> str:
    """Map an agent's provider / metadata to a closed ``LOOKED_UP_AGENT_TYPE`` value."""
    if isinstance(raw_provider, str) and raw_provider.strip():
        cleaned = raw_provider.strip()
        candidate = _PROVIDER_TO_RUNTIME.get(cleaned, cleaned)
        if candidate in KNOWN_RUNTIMES:
            return candidate
        return "other"
    if agent_metadata is not None:
        return normalise_known_agent_type(agent_metadata)
    return "unknown"


def _native_delivery_route(
    raw_provider: str | None, agent_metadata: dict | None
) -> str | None:
    if isinstance(raw_provider, str) and raw_provider.strip():
        route = _NATIVE_ROUTES_BY_PROVIDER.get(raw_provider.strip())
        if route is not None:
            return route
    if agent_metadata is not None:
        runtime = normalise_known_agent_type(agent_metadata)
        return _NATIVE_ROUTES_BY_PROVIDER.get(runtime)
    return None


async def _load_agent_provider_info(
    db: AsyncSession, tenant_id: str, agent_id: str
) -> tuple[str | None, dict | None, dict | None]:
    """Return ``(raw_provider, agent_metadata, definition_dict)`` for ``agent_id``."""
    def_row = (
        await db.execute(
            select(AgentDefinition).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
            )
        )
    ).scalar_one_or_none()
    definition = (
        def_row.definition
        if def_row is not None and isinstance(def_row.definition, dict)
        else None
    )
    raw_provider = (
        definition.get("provider")
        if definition is not None and isinstance(definition.get("provider"), str)
        else None
    )
    agent = await db.get(Agent, agent_id)
    metadata = (
        agent.metadata_
        if agent is not None and isinstance(agent.metadata_, dict)
        else None
    )
    return raw_provider, metadata, definition


async def record_skill_load(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    agent_id: str,
    skill_origin: str,
    delivery_route: str,
    skill_id: str | None = None,
    occurred_at: datetime | None = None,
) -> None:
    """Record a skill load in ``skill_usage_daily`` (for Library skills) and Amplitude.

    Runs in its own short transaction and never raises.
    """
    provider = "unknown"
    try:
        async with tenant_session(session_factory, tenant_id) as db, db.begin():
            raw_provider, metadata, _ = await _load_agent_provider_info(
                db, tenant_id, agent_id
            )
            provider = _normalise_provider(raw_provider, metadata)
            if skill_origin == "library" and skill_id is not None:
                await _USAGE_STORE.record_load(
                    db,
                    skill_id=skill_id,
                    agent_id=agent_id,
                    delivery_route=delivery_route,
                    occurred_at=occurred_at,
                )
    except Exception:
        logger.warning(
            "Failed to record skill load (agent=%s origin=%s route=%s); continuing",
            agent_id,
            skill_origin,
            delivery_route,
            exc_info=True,
        )
        return

    emit_safely(
        telemetry,
        "skill_loaded",
        {
            "skill_origin": skill_origin,
            "provider": provider,
            "delivery_route": delivery_route,
        },
    )


async def record_native_skill_activity(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    agent_id: str,
    title: str,
    occurred_at: datetime | None = None,
) -> None:
    """Record a native Claude Code / OpenCode ``Skill: <slug>`` tool completion.

    Runs in its own short transaction after the activity item commits and never raises.
    """
    if not title.startswith("Skill: "):
        return
    slug = title.removeprefix("Skill: ").strip()
    if not slug:
        return

    skill_origin = "local"
    provider = "unknown"
    delivery_route: str | None = None

    try:
        async with tenant_session(session_factory, tenant_id) as db, db.begin():
            raw_provider, metadata, definition = await _load_agent_provider_info(
                db, tenant_id, agent_id
            )
            delivery_route = _native_delivery_route(raw_provider, metadata)
            if delivery_route is None:
                return
            provider = _normalise_provider(raw_provider, metadata)

            attached = await _SKILL_STORE.list_agent_skills(db, agent_id)
            matched_library = next((s for s in attached if s.slug == slug), None)
            if matched_library is not None:
                skill_origin = "library"
                await _USAGE_STORE.record_load(
                    db,
                    skill_id=matched_library.id,
                    agent_id=agent_id,
                    delivery_route=delivery_route,
                    occurred_at=occurred_at,
                )
            else:
                base_skills = (
                    [s for s in (definition.get("skills") or []) if isinstance(s, dict)]
                    if definition is not None
                    else []
                )
                if any(entry.get("name") == slug for entry in base_skills):
                    skill_origin = "system"
                else:
                    skill_origin = "local"
    except Exception:
        logger.warning(
            "Failed to record native skill activity (agent=%s); continuing",
            agent_id,
            exc_info=True,
        )
        return

    emit_safely(
        telemetry,
        "skill_loaded",
        {
            "skill_origin": skill_origin,
            "provider": provider,
            "delivery_route": delivery_route,
        },
    )

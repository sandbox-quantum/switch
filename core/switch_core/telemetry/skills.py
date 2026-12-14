"""Server-side skill load recording (daily rollups + Amplitude telemetry).

Skill loads are recorded in a separate short transaction after the triggering
read or session-activity write has already succeeded, with a short
``SET LOCAL lock_timeout`` so a contended lock never stalls ``read_skill`` or
session-activity ingestion. Recording failures are logged and swallowed so
analytics never break an agent's skill read or session activity report, and a
failed rollup write never suppresses the Amplitude event.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, AgentDefinition
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.skill_usage_store import SkillUsageStore
from switch_core.providers.registry import agent_providers
from switch_core.telemetry.attribution import Attribution, Source
from switch_core.telemetry.service import emit_safely_as
from switch_core.telemetry.snapshot import normalise_known_agent_type

if TYPE_CHECKING:
    from switch_core.telemetry import TelemetryService

logger = logging.getLogger(__name__)

_SKILL_STORE = SkillStore()
_USAGE_STORE = SkillUsageStore()

_LOCK_TIMEOUT_SQL = text("SET LOCAL lock_timeout = '500ms'")

_PROVIDER_TO_RUNTIME: dict[str, str] = {
    p.id: p.known_agent_type for p in agent_providers()
}

_NATIVE_ROUTES_BY_PROVIDER: dict[str, str] = {
    "claude": "native_claude",
    "claude-code": "native_claude",
    "opencode": "native_opencode",
}


def _known_agent_type_of(
    raw_provider: str | None, agent_metadata: dict | None, *, agent_found: bool
) -> str:
    """Resolve ``known_agent_type`` via ``normalise_known_agent_type``."""
    if not agent_found and not raw_provider:
        return "unknown"
    if isinstance(raw_provider, str) and raw_provider.strip():
        cleaned = raw_provider.strip()
        mapped = _PROVIDER_TO_RUNTIME.get(cleaned, cleaned)
        return normalise_known_agent_type({"known_agent_type": mapped})
    return normalise_known_agent_type(agent_metadata)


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


async def _load_agent_facts(
    db: AsyncSession, tenant_id: str, agent_id: str
) -> tuple[str | None, dict | None, dict | None, str | None, bool]:
    """Return ``(raw_provider, agent_metadata, definition_dict, owner_id, agent_found)``."""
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
    agent = (
        await db.execute(
            select(Agent).where(
                Agent.tenant_id == tenant_id,
                Agent.id == agent_id,
            )
        )
    ).scalar_one_or_none()
    metadata = (
        agent.metadata_
        if agent is not None and isinstance(agent.metadata_, dict)
        else None
    )
    owner_id = agent.owner_id if agent is not None else None
    return raw_provider, metadata, definition, owner_id, agent is not None


async def _write_rollup_safely(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    skill_id: str,
    agent_id: str,
    delivery_route: str,
    recorded_at: datetime,
) -> None:
    try:
        async with tenant_session(session_factory, tenant_id) as db, db.begin():
            await db.execute(_LOCK_TIMEOUT_SQL)
            await _USAGE_STORE.record_load(
                db,
                skill_id=skill_id,
                agent_id=agent_id,
                delivery_route=delivery_route,
                occurred_at=recorded_at,
            )
    except IntegrityError:
        logger.info(
            "Skipped skill usage rollup (skill=%s or agent=%s no longer exists)",
            skill_id,
            agent_id,
        )
    except Exception:
        logger.warning(
            "Failed to record skill usage rollup (agent=%s route=%s); continuing",
            agent_id,
            delivery_route,
            exc_info=True,
        )


async def record_skill_load(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    agent_id: str,
    skill_origin: str,
    delivery_route: str,
    source: Source,
    skill_id: str | None = None,
) -> None:
    """Record a skill load in ``skill_usage_daily`` (for Library skills) and Amplitude.

    Always uses server UTC time, runs in its own short transaction with a lock
    timeout, never raises, and still emits Amplitude telemetry if the rollup
    write fails.
    """
    recorded_at = datetime.now(UTC)
    known_agent_type = "unknown"
    owner_id: str | None = None
    try:
        async with tenant_session(session_factory, tenant_id) as db:
            raw_provider, metadata, _, owner_id, found = await _load_agent_facts(
                db, tenant_id, agent_id
            )
            known_agent_type = _known_agent_type_of(
                raw_provider, metadata, agent_found=found
            )
    except Exception:
        logger.warning(
            "Failed to read agent facts for skill load (agent=%s); continuing",
            agent_id,
            exc_info=True,
        )

    if skill_origin == "library" and skill_id is not None:
        await _write_rollup_safely(
            session_factory,
            tenant_id=tenant_id,
            skill_id=skill_id,
            agent_id=agent_id,
            delivery_route=delivery_route,
            recorded_at=recorded_at,
        )

    emit_safely_as(
        telemetry,
        "skill_loaded",
        Attribution(source=source, person=owner_id, on_behalf=True),
        {
            "skill_origin": skill_origin,
            "known_agent_type": known_agent_type,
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
    source: Source,
) -> None:
    """Record a native Claude Code / OpenCode ``Skill: <slug>`` tool completion.

    Always uses server UTC time, checks built-in skills before Library skills
    (matching ``merge_assignment_skills`` precedence), runs in its own short
    transaction with a lock timeout, and never raises.
    """
    if not title.startswith("Skill: "):
        return
    slug = title.removeprefix("Skill: ").strip()
    if not slug:
        return

    recorded_at = datetime.now(UTC)
    skill_origin = "local"
    known_agent_type = "unknown"
    owner_id: str | None = None
    delivery_route: str | None = None
    matched_skill_id: str | None = None

    try:
        async with tenant_session(session_factory, tenant_id) as db:
            (
                raw_provider,
                metadata,
                definition,
                owner_id,
                found,
            ) = await _load_agent_facts(db, tenant_id, agent_id)
            delivery_route = _native_delivery_route(raw_provider, metadata)
            if delivery_route is None:
                return
            known_agent_type = _known_agent_type_of(
                raw_provider, metadata, agent_found=found
            )

            base_skills = (
                [s for s in (definition.get("skills") or []) if isinstance(s, dict)]
                if definition is not None
                else []
            )
            if any(entry.get("name") == slug for entry in base_skills):
                skill_origin = "system"
            else:
                attached = await _SKILL_STORE.list_agent_skills(db, agent_id)
                matched_library = next((s for s in attached if s.slug == slug), None)
                if matched_library is not None:
                    skill_origin = "library"
                    matched_skill_id = matched_library.id
                else:
                    skill_origin = "local"
    except Exception:
        logger.warning(
            "Failed to classify native skill activity (agent=%s); continuing",
            agent_id,
            exc_info=True,
        )
        return

    if skill_origin == "library" and matched_skill_id is not None:
        await _write_rollup_safely(
            session_factory,
            tenant_id=tenant_id,
            skill_id=matched_skill_id,
            agent_id=agent_id,
            delivery_route=delivery_route,
            recorded_at=recorded_at,
        )

    emit_safely_as(
        telemetry,
        "skill_loaded",
        Attribution(source=source, person=owner_id, on_behalf=True),
        {
            "skill_origin": skill_origin,
            "known_agent_type": known_agent_type,
            "delivery_route": delivery_route,
        },
    )

"""Server-side recording and pseudonymous product telemetry for skill loads.

Runs in its own short transaction (with `SET LOCAL lock_timeout = '2s'` and
`SET LOCAL statement_timeout = '2s'`) after a `read_skill` (`SKILL.md` only) or
a native `Skill: <slug>` tool-activity completion has committed. A database,
timeout, or telemetry error logs one warning line (no traceback) and is
swallowed so recording usage never breaks or stalls an agent's tool call or
session activity stream.

Amplitude receives only closed-enum values (`skill_origin`, `provider`,
`delivery_route`) — never skill slugs, names, content, or raw IDs.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, AgentDefinition, Skill, agent_user_skills
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.server_settings_store import (
    ensure_skill_usage_counted_since_unscoped,
)
from switch_core.db.stores.skill_usage_store import SkillUsageStore
from switch_core.telemetry.attribution import Attribution, current_attribution
from switch_core.telemetry.catalogue import PROVIDER
from switch_core.telemetry.service import emit_safely_as
from switch_core.telemetry.snapshot import normalise_known_agent_type

if TYPE_CHECKING:
    from switch_core.telemetry import TelemetryService

logger = logging.getLogger(__name__)
_USAGE_STORE = SkillUsageStore()

_LOCK_TIMEOUT_SQL = text("SET LOCAL lock_timeout = '2s'")
_STATEMENT_TIMEOUT_SQL = text("SET LOCAL statement_timeout = '2s'")

_RUNTIME_TO_PROVIDER: dict[str, str] = {
    "claude-code": "claude",
}

# Codex reads Library skills directly off disk without a `read_skill` call or a
# native `Skill:` activity item, so its loads are not counted yet.
_UNTRACKED_USAGE_PROVIDERS: frozenset[str] = frozenset({"codex"})


def _normalise_provider(raw: object) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in PROVIDER.values:
            return cleaned
        mapped = _RUNTIME_TO_PROVIDER.get(cleaned)
        if mapped and mapped in PROVIDER.values:
            return mapped
    return "other"


def agent_provider(agent: Agent, definition: dict[str, Any] | None = None) -> str:
    """Resolve an agent's normalised provider from its definition or metadata."""
    raw_provider = (
        definition.get("provider")
        if isinstance(definition, dict) and definition.get("provider")
        else normalise_known_agent_type(agent.metadata_)
    )
    return _normalise_provider(raw_provider)


def agent_usage_tracked(agent: Agent, definition: dict[str, Any] | None = None) -> bool:
    """Whether Library skill loads are currently tracked for this agent."""
    return agent_provider(agent, definition) not in _UNTRACKED_USAGE_PROVIDERS


async def record_skill_load(
    session_factory: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService | None,
    *,
    tenant_id: str,
    agent_id: str,
    slug: str,
    delivery_route: str | None = None,
    known_library_skill_id: str | None = None,
    known_is_system: bool | None = None,
) -> None:
    """Record one skill load in `skill_usage_daily` (for Library skills) using
    server UTC time and emit the pseudonymous `skill_loaded` telemetry event.
    Never raises."""
    cleaned_slug = slug.strip()
    if not cleaned_slug:
        return
    used_at = datetime.now(UTC)
    source = current_attribution().source

    owner_id: str | None = None
    provider = "other"
    resolved_route = delivery_route or "native_claude"
    skill_origin = "local"

    try:
        async with tenant_session(session_factory, tenant_id) as db, db.begin():
            await db.execute(_LOCK_TIMEOUT_SQL)
            await db.execute(_STATEMENT_TIMEOUT_SQL)
            agent = (
                await db.execute(
                    select(Agent).where(
                        Agent.tenant_id == tenant_id,
                        Agent.id == agent_id,
                    )
                )
            ).scalar_one_or_none()
            if agent is None:
                return
            owner_id = agent.owner_id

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
                else {}
            )
            provider = agent_provider(agent, definition)

            if delivery_route is None:
                resolved_route = (
                    "native_opencode" if provider == "opencode" else "native_claude"
                )

            skill_id: str | None = None
            if known_library_skill_id is not None:
                skill_origin = "library"
                skill_id = known_library_skill_id
            elif known_is_system is True:
                skill_origin = "system"
            else:
                built_in_names = {
                    str(s.get("name") or "").strip()
                    for s in (definition.get("skills") or [])
                    if isinstance(s, dict) and s.get("name")
                }
                if cleaned_slug == "switch" or cleaned_slug in built_in_names:
                    skill_origin = "system"
                else:
                    attached_skill_id = (
                        await db.execute(
                            select(Skill.id)
                            .join(
                                agent_user_skills,
                                (agent_user_skills.c.tenant_id == Skill.tenant_id)
                                & (agent_user_skills.c.skill_id == Skill.id),
                            )
                            .where(
                                Skill.tenant_id == tenant_id,
                                agent_user_skills.c.tenant_id == tenant_id,
                                agent_user_skills.c.agent_id == agent_id,
                                Skill.slug == cleaned_slug,
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if attached_skill_id is not None:
                        skill_origin = "library"
                        skill_id = attached_skill_id
                    else:
                        skill_origin = "local"

            if skill_origin == "library" and skill_id is not None:
                await _USAGE_STORE.record_load(
                    db,
                    tenant_id=tenant_id,
                    skill_id=skill_id,
                    agent_id=agent_id,
                    delivery_route=resolved_route,
                    used_at=used_at,
                )
    except Exception as exc:
        raw_msg = str(getattr(exc, "orig", exc) or exc).strip()
        first_line = raw_msg.splitlines()[0] if raw_msg else ""
        logger.warning(
            "Dropped skill load count for agent %s: %s: %s",
            agent_id,
            type(exc).__name__,
            first_line,
        )
        return

    if skill_origin == "library":
        try:
            await ensure_skill_usage_counted_since_unscoped(
                session_factory, now=used_at
            )
        except Exception as exc:
            raw_msg = str(getattr(exc, "orig", exc) or exc).strip()
            first_line = raw_msg.splitlines()[0] if raw_msg else ""
            logger.warning(
                "Failed to stamp skill_usage_counted_since: %s: %s",
                type(exc).__name__,
                first_line,
            )

    emit_safely_as(
        telemetry,
        "skill_loaded",
        Attribution(source=source, person=owner_id, on_behalf=True),
        {
            "skill_origin": skill_origin,
            "provider": provider,
            "delivery_route": resolved_route,
        },
    )

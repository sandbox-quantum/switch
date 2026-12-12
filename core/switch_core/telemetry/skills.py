"""Server-side recording and pseudonymous product telemetry for skill loads.

Runs in its own short transaction after a `read_skill` (`SKILL.md` only) or a
native `Skill: <slug>` tool-activity completion has committed. A database or
telemetry error is logged and swallowed so recording usage never breaks an
agent's tool call or session activity stream.

Amplitude receives only closed-enum values (`skill_origin`, `provider`,
`delivery_route`) — never skill slugs, names, content, or raw IDs.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Agent, AgentDefinition, Skill, agent_user_skills
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_usage_store import SkillUsageStore
from switch_core.telemetry.attribution import Attribution, current_attribution
from switch_core.telemetry.catalogue import PROVIDER
from switch_core.telemetry.service import emit_safely_as

if TYPE_CHECKING:
    from switch_core.telemetry import TelemetryService

logger = logging.getLogger(__name__)
_USAGE_STORE = SkillUsageStore()

_CONNECTOR_TO_PROVIDER: dict[str, str] = {
    "claude_code": "claude",
    "claude": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "cursor": "cursor",
    "antigravity": "antigravity",
    "pi": "pi",
    "copilot": "copilot",
    "kiro": "kiro",
    "goose": "goose",
    "qwen": "qwen",
    "droid": "droid",
    "cline": "cline",
    "junie": "junie",
    "hermes": "hermes",
}


def _normalise_provider(raw: object) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in PROVIDER.values:
            return cleaned
        mapped = _CONNECTOR_TO_PROVIDER.get(cleaned)
        if mapped and mapped in PROVIDER.values:
            return mapped
    return "other"


async def record_skill_load(
    session_factory: async_sessionmaker[AsyncSession],
    telemetry: TelemetryService | None,
    *,
    tenant_id: str,
    agent_id: str,
    slug: str,
    delivery_route: str | None = None,
    occurred_at: datetime | None = None,
    known_library_skill_id: str | None = None,
    known_is_system: bool | None = None,
) -> None:
    """Record one skill load in `skill_usage_daily` (for Library skills) and emit
    the pseudonymous `skill_loaded` telemetry event. Never raises."""
    cleaned_slug = slug.strip()
    if not cleaned_slug:
        return
    used_at = (occurred_at or datetime.now(UTC)).astimezone(UTC)
    source = current_attribution().source

    owner_id: str | None = None
    provider = "other"
    resolved_route = delivery_route or "native_claude"
    skill_origin = "local"

    try:
        async with tenant_session(session_factory, tenant_id) as db, db.begin():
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
            raw_provider = definition.get("provider") or agent.connector_type
            provider = _normalise_provider(raw_provider)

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
    except Exception:
        logger.warning(
            "Failed to record skill load for agent %s; continuing.",
            agent_id,
            exc_info=True,
        )
        return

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

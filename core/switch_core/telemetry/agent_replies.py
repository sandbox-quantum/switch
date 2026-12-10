"""Telemetry about agents' replies: an agent's first answer, and a turn that
ended without one.

`agent_first_reply` is sent once per agent, the first time it posts, with the
time since it was created and the route it came by, so the time from "switch-
buddy made me an agent" to "it answered" is measurable on any deployment.

`agent_turn_unanswered` is sent when an agent's session host posts its fixed
"I finished without replying." line for a turn the agent ended without
posting (`agent-providers` `unpostedReply`). The line is recognised by its
wording; nothing of it, or of any message, is sent.

Both run on an agent's own post and never raise into it.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    Agent,
    AuditEvent,
    TelemetryMilestone,
    TemplateInstallResource,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.origins import agent_origins, is_buddy
from switch_core.telemetry.service import TelemetryService, emit_safely

logger = logging.getLogger(__name__)

# What the session host posts for a turn that ended without the agent posting
# (`agent-providers/src/host/session-host.ts`, `unpostedReply`): exactly this
# when the turn completed, this followed by "The turn failed…" when it failed.
UNANSWERED_PREFIX = "I finished without replying."

CLAIM_PREFIX = "agent_first_reply:"

# Agents this process has already seen post, so a busy agent costs one claim
# attempt per process, not one per message. Bounded: past it, the claim (a
# row per agent) is what keeps the event to one.
_SEEN_LIMIT = 50_000
_seen: set[str] = set()


def unanswered_outcome(content: str) -> str | None:
    """`completed` or `failed` for the host's unanswered-turn line, None for
    anything else an agent says."""
    if content == UNANSWERED_PREFIX:
        return "completed"
    if content.startswith(UNANSWERED_PREFIX + " The turn failed"):
        return "failed"
    return None


async def _created_by_buddy(session: AsyncSession, agent_id: str) -> bool:
    """Whether a switch-buddy created the agent, from the audit log's record
    of an agent created by an agent. False with no such record, which includes
    a creation its owner had to confirm."""
    creator = await session.scalar(
        select(AuditEvent.details["created_by_agent_id"].astext)
        .where(
            AuditEvent.action == AuditAction.AGENT_CREATED_BY_AGENT,
            AuditEvent.target_id == agent_id,
        )
        .limit(1)
    )
    return await is_buddy(session, creator)


async def _owners_first_agent(session: AsyncSession, agent: Agent) -> bool:
    """Whether `agent` is its owner's first top-level agent other than a
    switch-buddy: not a buddy or subagent itself, and no other top-level agent
    of theirs, Buddy aside, was created before it."""
    if agent.owner_id is None or agent.parent_agent_id is not None:
        return False
    if await is_buddy(session, agent.id):
        return False
    earlier = list(
        await session.scalars(
            select(Agent.id).where(
                Agent.owner_id == agent.owner_id,
                Agent.id != agent.id,
                Agent.parent_agent_id.is_(None),
                Agent.created_at < agent.created_at,
            )
        )
    )
    if not earlier:
        return True
    origins = await agent_origins(session, earlier)
    return all(origin == "buddy" for origin in origins.values())


async def onboarding_ages(
    session: AsyncSession, owner_id: str | None
) -> tuple[float | None, float | None]:
    """Seconds since the owner's account was created (about their first sign-
    in) and since their switch-buddy was (about onboarding starting), each None
    when it cannot be told. Read here so no identity leaves the server; shared
    with any event timing a person's onboarding."""
    if owner_id is None:
        return None, None
    owner = await session.get(User, owner_id)
    joined = age_days(owner.created_at) if owner is not None else None
    theirs = list(
        await session.execute(
            select(Agent.id, Agent.created_at).where(
                Agent.owner_id == owner_id, Agent.parent_agent_id.is_(None)
            )
        )
    )
    origins = await agent_origins(session, [row[0] for row in theirs])
    buddies = [row[1] for row in theirs if origins.get(row[0]) == "buddy"]
    buddy_days = [d for d in (age_days(c) for c in buddies) if d is not None]
    return (
        None if joined is None else max(0.0, joined * 86_400),
        max(buddy_days) * 86_400 if buddy_days else None,
    )


def _remember_seen(agent_id: str) -> None:
    if len(_seen) >= _SEEN_LIMIT:
        _seen.clear()
    _seen.add(agent_id)


async def report_agent_reply(
    telemetry: TelemetryService | None,
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    agent_id: str,
    content: str,
    *,
    check_unanswered: bool = True,
) -> None:
    """`agent_turn_unanswered` for the host's unanswered line, and
    `agent_first_reply` the first time the agent posts anything else."""
    if telemetry is None or not telemetry.enabled:
        return
    try:
        if check_unanswered:
            outcome = unanswered_outcome(content)
            if outcome is not None:
                async with tenant_session(session_factory, tenant_id) as session:
                    origin = (await agent_origins(session, [agent_id]))[agent_id]
                emit_safely(
                    telemetry,
                    "agent_turn_unanswered",
                    {"outcome": outcome, "agent_origin": origin},
                )
                return
        if agent_id in _seen:
            return
        # Read the agent, take the claim, and gather properties in a single
        # transaction so a transient failure rolls back the claim and leaves
        # `_seen` untouched.
        async with tenant_session(session_factory, tenant_id) as session:
            agent = await session.get(Agent, agent_id)
            if agent is None:
                return
            days = age_days(agent.created_at)
            if days is None:
                return
            claimed = (
                await session.execute(
                    pg_insert(TelemetryMilestone)
                    .values(name=f"{CLAIM_PREFIX}{agent_id}")
                    .on_conflict_do_nothing(index_elements=["name"])
                    .returning(TelemetryMilestone.name)
                )
            ).scalar_one_or_none() is not None
            if not claimed:
                _remember_seen(agent_id)
                return
            origin = (await agent_origins(session, [agent_id]))[agent_id]
            from_template = (
                await session.scalar(
                    select(TemplateInstallResource.id)
                    .where(TemplateInstallResource.agent_id == agent_id)
                    .limit(1)
                )
                is not None
            )
            by_buddy = await _created_by_buddy(session, agent_id)
            owners_first = await _owners_first_agent(session, agent)
            since_joined, since_buddy = await onboarding_ages(session, agent.owner_id)
            await session.commit()
        _remember_seen(agent_id)
        emit_safely(
            telemetry,
            "agent_first_reply",
            {
                "seconds_since_agent_created": max(0.0, days * 86_400),
                "agent_origin": origin,
                "created_by_buddy": by_buddy,
                "from_template": from_template,
                "owners_first_agent": owners_first,
                "seconds_since_owner_joined": since_joined,
                "seconds_since_buddy_created": since_buddy,
            },
        )
    except Exception:
        logger.warning(
            "Could not report agent %s's reply to telemetry", agent_id, exc_info=True
        )

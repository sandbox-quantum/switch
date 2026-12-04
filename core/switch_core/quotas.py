"""How much one person and one workspace may create.

Each agent is a credential, a send allowance of its own and an identity on
every connected chat platform; each room is work for every sweep of its
workspace. Signing in is all that creating either needs, so they are counted
here, in the database, so every process agrees: agents per person and per
workspace, subagents per agent, rooms (Console chats among them) per workspace and per person per
hour, API keys, controllers and live enrollment codes per person. A person is
counted in the bound workspace.

A request past a quota raises `QuotaExceeded` naming the setting, before
anything is written. The count is read, not reserved: requests in flight
together can each see room and each create, so a quota can be passed by as
many as one caller runs at once, which admission holds to a handful
(`gateway/admission.py`, `bridges/agent/admission.py`). Once a quota is
reached every later request is refused. Nothing that exists is deleted, and a person already
over a quota keeps using what they have. Deployment operators (`users.role ==
"admin"`) are exempt, as they are from the workspace quota
(`gateway_max_workspaces_per_user`): these bound self-service, and an operator
provisioning for other people is not that.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import (
    Agent,
    AgentController,
    AgentControllerEnrollmentCode,
    ApiKey,
    Room,
    User,
    require_tenant_id,
)

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

ROOM_RATE_WINDOW = timedelta(hours=1)


class QuotaExceeded(ValueError):
    """A request past a quota, in words for whoever made it."""


@dataclass(frozen=True)
class CreationQuotas:
    agents_per_user: int
    agents_per_workspace: int
    subagents_per_agent: int
    rooms_per_workspace: int
    rooms_per_user_per_hour: int
    api_keys_per_user: int
    controllers_per_user: int
    enrollment_codes_per_user: int

    @classmethod
    def from_config(cls, config: SwitchConfig) -> CreationQuotas:
        return cls(
            agents_per_user=config.quota_agents_per_user,
            agents_per_workspace=config.quota_agents_per_workspace,
            subagents_per_agent=config.quota_subagents_per_agent,
            rooms_per_workspace=config.quota_rooms_per_workspace,
            rooms_per_user_per_hour=config.quota_rooms_per_user_per_hour,
            api_keys_per_user=config.quota_api_keys_per_user,
            controllers_per_user=config.quota_controllers_per_user,
            enrollment_codes_per_user=config.quota_enrollment_codes_per_user,
        )


async def is_operator(session: AsyncSession, user_id: str | None) -> bool:
    if user_id is None:
        return False
    role = await session.scalar(select(User.role).where(User.id == user_id))
    return role == "admin"


async def _count(session: AsyncSession, model: Any, *where: Any) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(model)
        .where(model.tenant_id == require_tenant_id(), *where)
    )
    return int(count or 0)


# How far up a line of subagents the top is looked for. A line longer than
# this is counted from this far up, which still bounds it.
_LINE_DEPTH = 32


async def _top_agent(session: AsyncSession, agent_id: str) -> str:
    """The agent with no parent that `agent_id` is, or descends from."""
    for _ in range(_LINE_DEPTH):
        parent = await session.scalar(
            select(Agent.parent_agent_id).where(Agent.id == agent_id)
        )
        if parent is None:
            return agent_id
        agent_id = parent
    return agent_id


async def _subagents_under(session: AsyncSession, agent_id: str) -> int:
    """How many agents descend from `agent_id`, at any depth."""
    line = (
        select(Agent.id)
        .where(Agent.parent_agent_id == agent_id)
        .cte("line", recursive=True)
    )
    line = line.union(select(Agent.id).where(Agent.parent_agent_id == line.c.id))
    count = await session.scalar(select(func.count()).select_from(line))
    return int(count or 0)


def _refuse(
    have: int, what: str, limit: int, setting: str, whose: str, adding: int = 1
) -> None:
    if have + adding <= limit:
        return
    has = "have" if whose == "You" else "has"
    if adding == 1:
        said = (
            f"{whose} already {has} {have} {what}, the most this server allows "
            f"({setting}={limit})."
        )
    else:
        said = (
            f"{whose} {has} {have} {what}, and {adding} more would pass the most "
            f"this server allows ({setting}={limit}). Nothing was created."
        )
    raise QuotaExceeded(
        f"{said} Remove one you no longer use, or ask the server's operator to "
        "raise the limit."
    )


async def require_agent_room(
    session: AsyncSession,
    quotas: CreationQuotas,
    owner_id: str,
    parent_agent_id: str | None,
    adding: int = 1,
) -> None:
    """Refuse `adding` new agents for `owner_id` past a quota. An agent is
    held to its owner's quota and the workspace's; a subagent to the quota of
    subagents of the agent at the top of its line, already counted there. A
    subagent's own subagents count with it, so a line of them, each with one
    child, is held to the same number as one agent's. Adding none (agents
    registering again) is never refused."""
    if adding <= 0 or await is_operator(session, owner_id):
        return
    if parent_agent_id is not None:
        _refuse(
            await _subagents_under(session, await _top_agent(session, parent_agent_id)),
            "subagents",
            quotas.subagents_per_agent,
            "QUOTA_SUBAGENTS_PER_AGENT",
            "This agent",
            adding,
        )
        return
    top_level = Agent.parent_agent_id.is_(None)
    _refuse(
        await _count(session, Agent, Agent.owner_id == owner_id, top_level),
        "agents in this workspace",
        quotas.agents_per_user,
        "QUOTA_AGENTS_PER_USER",
        "You",
        adding,
    )
    _refuse(
        await _count(session, Agent, top_level),
        "agents",
        quotas.agents_per_workspace,
        "QUOTA_AGENTS_PER_WORKSPACE",
        "This workspace",
        adding,
    )


async def require_room_room(
    session: AsyncSession,
    quotas: CreationQuotas,
    created_by: str | None,
    now: datetime,
) -> None:
    """Refuse a new room past the workspace's quota, or past its creator's
    rate. A room no person made (one a bridge makes for a channel) is held to
    the workspace's quota alone."""
    if await is_operator(session, created_by):
        return
    # Archived rooms are not counted: archiving one is how a workspace at its
    # quota makes room, and a long-lived workspace keeps its history.
    _refuse(
        await _count(session, Room, Room.archived_at.is_(None)),
        "rooms and chats",
        quotas.rooms_per_workspace,
        "QUOTA_ROOMS_PER_WORKSPACE",
        "This workspace",
    )
    if created_by is None:
        return
    _refuse(
        await _count(
            session,
            Room,
            Room.created_by == created_by,
            Room.created_at >= now - ROOM_RATE_WINDOW,
        ),
        "rooms and chats created in the last hour",
        quotas.rooms_per_user_per_hour,
        "QUOTA_ROOMS_PER_USER_PER_HOUR",
        "You",
    )


async def require_unarchive_room(
    session: AsyncSession,
    quotas: CreationQuotas,
    acting_user_id: str | None,
    adding: int,
) -> None:
    """Refuse bringing `adding` archived rooms back past the workspace's room
    quota, which counts only rooms not archived: otherwise archiving and
    unarchiving would get round it. Operators are exempt, as from creating."""
    if adding == 0 or await is_operator(session, acting_user_id):
        return
    have = await _count(session, Room, Room.archived_at.is_(None))
    limit = quotas.rooms_per_workspace
    if have + adding <= limit:
        return
    room_s = "room" if adding == 1 else f"{adding} rooms"
    raise QuotaExceeded(
        f"This workspace has {have} rooms and chats that are not archived, and "
        f"bringing back the {room_s} would pass the most this server allows "
        f"(QUOTA_ROOMS_PER_WORKSPACE={limit}). Nothing was unarchived. Archive "
        "one you no longer use, or ask the server's operator to raise the limit."
    )


async def require_api_key_room(
    session: AsyncSession, quotas: CreationQuotas, user_id: str, key_type: str
) -> None:
    """Refuse a new API key of `key_type` for `user_id` past their quota."""
    if await is_operator(session, user_id):
        return
    _refuse(
        await _count(
            session, ApiKey, ApiKey.user_id == user_id, ApiKey.type == key_type
        ),
        "API keys in this workspace",
        quotas.api_keys_per_user,
        "QUOTA_API_KEYS_PER_USER",
        "You",
    )


async def require_controller_room(
    session: AsyncSession, quotas: CreationQuotas, owner_id: str
) -> None:
    """Refuse a new controller for `owner_id` past their quota. Revoked ones
    are not counted."""
    if await is_operator(session, owner_id):
        return
    _refuse(
        await _count(
            session,
            AgentController,
            AgentController.owner_id == owner_id,
            AgentController.revoked_at.is_(None),
        ),
        "machines enrolled in this workspace",
        quotas.controllers_per_user,
        "QUOTA_CONTROLLERS_PER_USER",
        "You",
    )


async def require_enrollment_code_room(
    session: AsyncSession, quotas: CreationQuotas, owner_id: str, now: datetime
) -> None:
    """Refuse a new enrollment code for `owner_id` past their quota of codes
    still usable: unused and unexpired."""
    if await is_operator(session, owner_id):
        return
    _refuse(
        await _count(
            session,
            AgentControllerEnrollmentCode,
            AgentControllerEnrollmentCode.owner_id == owner_id,
            AgentControllerEnrollmentCode.used_at.is_(None),
            AgentControllerEnrollmentCode.expires_at > now,
            AgentControllerEnrollmentCode.machine_workspace_id.is_(None),
        ),
        "enrollment codes not yet used",
        quotas.enrollment_codes_per_user,
        "QUOTA_ENROLLMENT_CODES_PER_USER",
        "You",
    )


def utc_now() -> datetime:
    return datetime.now(UTC)


UNLIMITED = CreationQuotas(
    agents_per_user=2**31,
    agents_per_workspace=2**31,
    subagents_per_agent=2**31,
    rooms_per_workspace=2**31,
    rooms_per_user_per_hour=2**31,
    api_keys_per_user=2**31,
    controllers_per_user=2**31,
    enrollment_codes_per_user=2**31,
)

"""Gateway routes for Library skills on a room.

A room's owner and its room admins put skills on the room (the room policy's
`skills` action); a skill's owner in the room may also take their own off.
Every agent in the room whose owner may use a skill gets it in its session
there. What each agent is sent, and why not, comes from the one resolver
(`skills_service.resolve_agents_room_skills`), so the list says what the
devices get.

People see only the skills they may use themselves: a private skill on a room
is shown to its owner alone, and nobody else learns its name from the list.
Mounted only with the `skills` feature flag, like the Library's own routes.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.authz import Principal, owns
from switch_core.db.models import Agent, Room, Skill, User, require_tenant_id
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import (
    KeptCopyNotAttachable,
    RoomAttachment,
    SkillStore,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import (
    caller_principal,
    decide_room_action,
    get_current_user,
    get_tenant_is_admin,
    require_room_access,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_client_lifecycle,
    get_room_store,
    get_session,
)
from switch_core.room_policy import RoomAction
from switch_core.room_skill_notices import tell_room_skill_change
from switch_core.room_skills import RoomSkillsResolution, RoomSkillStatus
from switch_core.skill_access import can_read_skill
from switch_core.skills_service import (
    AttachRoomNotFound,
    SkillAttachConflictError,
    SkillAttachLimitError,
    SkillNotReadable,
    attach_skill_to_room,
    detach_skill_from_room,
    resolve_agents_room_skills,
)

router = APIRouter()
_store = SkillStore()
_users = UserStore()


class RoomSkillPerson(BaseModel):
    id: str
    name: str | None = None


# Why another person's agent isn't sent a skill, when the reason would tell
# the viewer about skills they can't see: it has one of its own of that name,
# or the room has another. Said only as `not_sent`.
_HIDDEN_REASONS = frozenset({"own_skill_same_name", "room_skill_same_name"})


class RoomSkillReach(BaseModel):
    """Whether one agent in the room is sent the skill, and if not, why. For
    an agent the viewer doesn't own, a reason that would name a skill they
    can't see is only `not_sent`."""

    agent_id: str
    agent_name: str
    display_name: str | None = None
    status: RoomSkillStatus | Literal["not_sent"]


class RoomSkillEntry(BaseModel):
    id: str
    name: str
    title: str
    description: str
    owner: RoomSkillPerson
    # Shared with the workspace; a private one reaches only its owner's agents
    # (`only_owner_agents`), and only its owner sees it here.
    shared: bool
    only_owner_agents: bool
    attached_by: RoomSkillPerson | None = None
    attached_at: str
    can_detach: bool
    reach: list[RoomSkillReach]


async def _require_room(
    session: AsyncSession,
    room_store: RoomStore,
    room_id: str,
    user: User,
    is_admin: bool,
    action: RoomAction,
    *,
    owns_target: bool = False,
) -> Room:
    return await require_room_access(
        session,
        room_store,
        room_id,
        user,
        action,
        is_admin,
        owns_target=owns_target,
    )


async def _entries(
    session: AsyncSession,
    room_store: RoomStore,
    room: Room,
    principal: Principal,
    user: User,
    only_skill_id: str | None = None,
) -> list[RoomSkillEntry]:
    """The room's skills that ``user`` may use, each with what every agent in
    the room is sent of it."""
    sharing_on = await _store.sharing_on(session)
    attachments = [
        a
        for a in await _store.list_room_attachments(session, [room.id])
        if can_read_skill(a.skill, user.id, sharing_on=sharing_on)
        and (only_skill_id is None or a.skill.id == only_skill_id)
    ]
    if not attachments:
        return []
    agent_ids = await room_store.get_agent_ids(session, room.id)
    agents = {
        agent.id: agent
        for agent in (
            await session.execute(
                select(Agent).where(
                    Agent.tenant_id == require_tenant_id(), Agent.id.in_(agent_ids)
                )
            )
        )
        .scalars()
        .all()
    }
    resolved = await resolve_agents_room_skills(session, list(agents))
    names = await _users.names_by_id(
        session,
        {a.skill.owner_id for a in attachments}
        | {a.attached_by for a in attachments if a.attached_by is not None},
    )
    may_remove_any = (
        await decide_room_action(session, room_store, room, principal, "skills")
    ).allowed
    may_remove_own = (
        may_remove_any
        or (
            await decide_room_action(
                session, room_store, room, principal, "skills", owns_target=True
            )
        ).allowed
    )
    entries: list[RoomSkillEntry] = []
    for attachment in attachments:
        skill = attachment.skill
        can_detach = may_remove_any or (
            may_remove_own and owns(principal, skill.owner_id)
        )
        reach = [
            RoomSkillReach(
                agent_id=agent.id,
                agent_name=agent.name,
                display_name=agent.display_name,
                status=_shown_status(
                    _status(resolved.get(agent.id), room.id, attachment),
                    viewer_owns=agent.owner_id == user.id,
                ),
            )
            for agent in sorted(agents.values(), key=lambda a: (a.name, a.id))
            # An archived room gives its agents nothing.
            if room.archived_at is None
        ]
        entries.append(
            RoomSkillEntry(
                id=skill.id,
                name=skill.slug,
                title=skill.title,
                description=skill.description,
                owner=RoomSkillPerson(
                    id=skill.owner_id, name=names.get(skill.owner_id)
                ),
                shared=skill.read_visibility == "public",
                # Reaches only its owner's agents: private, or any skill
                # while the workspace's sharing is off.
                only_owner_agents=skill.read_visibility != "public" or not sharing_on,
                attached_by=(
                    RoomSkillPerson(
                        id=attachment.attached_by,
                        name=names.get(attachment.attached_by),
                    )
                    if attachment.attached_by is not None
                    else None
                ),
                attached_at=attachment.attached_at.isoformat(),
                can_detach=can_detach,
                reach=reach,
            )
        )
    return entries


async def _privacy(session: AsyncSession, skill: Skill, user: User) -> dict[str, Any]:
    """How a person's change to the room's skills is told: whether the skill
    is private there, and whose agents it is for when the person owns it."""
    sharing_on = await _store.sharing_on(session)
    return {
        "private": skill.read_visibility != "public" or not sharing_on,
        "for_whom": "their own agents" if skill.owner_id == user.id else None,
    }


def _shown_status(
    status: RoomSkillStatus, *, viewer_owns: bool
) -> RoomSkillStatus | Literal["not_sent"]:
    return "not_sent" if not viewer_owns and status in _HIDDEN_REASONS else status


def _status(
    resolution: RoomSkillsResolution | None, room_id: str, attachment: RoomAttachment
) -> RoomSkillStatus:
    if resolution is not None:
        found = resolution.status.get((room_id, attachment.skill.id))
        if found is not None:
            return found
    # An agent in no room with skills the resolver could read: nothing to say
    # but that the server couldn't load it for them.
    return "skill_unavailable"


@router.get("/rooms/{room_id}/skills", response_model=list[RoomSkillEntry])
async def list_room_skills(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> list[RoomSkillEntry]:
    """The room's skills the caller may use, with what each agent in the room
    is sent. Anyone who can see the room."""
    room = await _require_room(session, room_store, room_id, user, is_admin, "read")
    return await _entries(
        session, room_store, room, caller_principal(user, is_admin), user
    )


@router.post(
    "/rooms/{room_id}/skills/{skill_id}",
    response_model=RoomSkillEntry,
    status_code=201,
)
async def attach_room_skill(
    room_id: str,
    skill_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomSkillEntry:
    """Put a skill the caller may use on the room. The room's owner and its
    room admins only. 404 for a skill the caller may not use; 409 for a kept
    copy, a second skill of the same name, or a full room."""
    room = await _require_room(session, room_store, room_id, user, is_admin, "skills")
    try:
        skill, added = await attach_skill_to_room(
            session,
            user_id=user.id,
            room_id=room.id,
            skill_id=skill_id,
            attached_by_kind="user",
            telemetry=current_telemetry(),
        )
    except (SkillNotReadable, AttachRoomNotFound) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except KeptCopyNotAttachable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (SkillAttachConflictError, SkillAttachLimitError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    if added:
        await tell_room_skill_change(
            get_client_lifecycle(),
            room,
            actor=user.name,
            skill=skill,
            added=True,
            **await _privacy(session, skill, user),
        )
    entries = await _entries(
        session,
        room_store,
        room,
        caller_principal(user, is_admin),
        user,
        only_skill_id=skill_id,
    )
    if not entries:
        # Taken off, or made private, between the commit and this read.
        raise HTTPException(status_code=404, detail="Skill not found")
    return entries[0]


@router.delete("/rooms/{room_id}/skills/{skill_id}", status_code=204)
async def detach_room_skill(
    room_id: str,
    skill_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> None:
    """Take a skill off the room: its owner or a room admin, or the skill's
    owner if they are in the room."""
    skill = await _store.get(session, skill_id)
    room = await _require_room(
        session,
        room_store,
        room_id,
        user,
        is_admin,
        "skills",
        owns_target=skill is not None
        and owns(caller_principal(user, is_admin), skill.owner_id),
    )
    removed = await detach_skill_from_room(
        session,
        room_id=room.id,
        skill_id=skill_id,
        detached_by_kind="user",
        telemetry=current_telemetry(),
    )
    await session.commit()
    if removed and skill is not None:
        await tell_room_skill_change(
            get_client_lifecycle(),
            room,
            actor=user.name,
            skill=skill,
            added=False,
            **await _privacy(session, skill, user),
        )


class AgentRoomSkill(BaseModel):
    id: str
    name: str
    title: str
    description: str
    owner: RoomSkillPerson
    shared: bool
    status: RoomSkillStatus


class AgentRoomSkills(BaseModel):
    """The skills one of the agent's rooms gives it, which it has only there."""

    room_id: str
    room_name: str
    skills: list[AgentRoomSkill]


@router.get("/agents/{agent_id}/room-skills", response_model=list[AgentRoomSkills])
async def list_agent_room_skills(
    agent_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    user: Annotated[User, Depends(get_current_user)],
) -> list[AgentRoomSkills]:
    """For the agent's owner: each active room the agent is in that has
    skills the owner may use, most recently used first (as the agent is
    served them), with what the agent is sent of each.
    A skill the owner may not use is never the agent's, and isn't listed."""
    agent = (
        await session.execute(
            select(Agent).where(
                Agent.id == agent_id, Agent.tenant_id == require_tenant_id()
            )
        )
    ).scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if agent.owner_id != user.id:
        raise HTTPException(
            status_code=403, detail="Only the agent's owner can see its skills"
        )
    resolution = (await resolve_agents_room_skills(session, [agent.id])).get(agent.id)
    if resolution is None:
        return []
    sharing_on = await _store.sharing_on(session)
    room_ids = list(dict.fromkeys(room_id for room_id, _ in resolution.status))
    rooms = {
        room.id: room
        for room in (
            await session.execute(
                select(Room).where(
                    Room.tenant_id == require_tenant_id(), Room.id.in_(room_ids)
                )
            )
        )
        .scalars()
        .all()
    }
    attachments = await _store.list_room_attachments(session, room_ids)
    names = await _users.names_by_id(session, {a.skill.owner_id for a in attachments})
    by_room: dict[str, list[AgentRoomSkill]] = {}
    for attachment in attachments:
        skill = attachment.skill
        status = resolution.status.get((attachment.room_id, skill.id))
        if status is None or not can_read_skill(skill, user.id, sharing_on=sharing_on):
            continue
        by_room.setdefault(attachment.room_id, []).append(
            AgentRoomSkill(
                id=skill.id,
                name=skill.slug,
                title=skill.title,
                description=skill.description,
                owner=RoomSkillPerson(
                    id=skill.owner_id, name=names.get(skill.owner_id)
                ),
                shared=skill.read_visibility == "public",
                status=status,
            )
        )
    ordered = [
        rooms[rid] for rid in resolution.ranked if rid in by_room and rid in rooms
    ]
    return [
        AgentRoomSkills(room_id=room.id, room_name=room.name, skills=by_room[room.id])
        for room in ordered
    ]

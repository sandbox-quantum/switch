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

from collections.abc import Callable, Iterable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import room_policy
from switch_core.authz import Principal, owns
from switch_core.db.models import (
    Agent,
    CollaborationBridge,
    Room,
    Skill,
    User,
    require_tenant_id,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.skill_store import (
    KeptCopyNotAttachable,
    SkillStore,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import (
    caller_principal,
    decide_room_action,
    get_current_user,
    get_tenant_is_admin,
    readable_room_ids,
    require_room_access,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_client_lifecycle,
    get_room_store,
    get_session,
)
from switch_core.room_policy import RoomAction, RoomCaller
from switch_core.room_read_only import RoomReadOnly, read_only_state
from switch_core.room_skill_notices import tell_room_skill_change
from switch_core.room_skills import RoomSkillsResolution, RoomSkillStatus
from switch_core.skill_access import can_read_skill
from switch_core.skill_limits import get_skill_limits
from switch_core.skills_service import (
    AttachRoomNotFound,
    SkillAttachConflictError,
    SkillAttachLimitError,
    SkillNotReadable,
    agents_needing_device_update,
    attach_skill_to_room,
    detach_skill_from_room,
    load_room_skill_inputs,
    resolve_agents_room_skills,
)

router = APIRouter()
_store = SkillStore()
_users = UserStore()


class RoomSkillPerson(BaseModel):
    id: str
    name: str | None = None


class RoomSkillReach(BaseModel):
    """An agent in the room. For one of the viewer's own agents, whether it
    is sent the skill and if not, why; for anyone else's, nothing more than
    that it is in the room: whether another person's agent gets a skill can
    say what that agent has, or which skills the viewer can't see are on
    the room."""

    agent_id: str
    agent_name: str
    display_name: str | None = None
    owner_id: str | None = None
    # Null for an agent the viewer doesn't own.
    status: RoomSkillStatus | None = None
    # Whether it is on a device that doesn't take room skills yet: by the
    # device alone, so shown for anyone's agent.
    device_needs_update: bool = False


class RoomSkillEntry(BaseModel):
    id: str
    # The skill's short name, as `slug` (as the Library calls it) and `name`.
    name: str
    slug: str
    title: str
    description: str
    owner: RoomSkillPerson
    # Shared with the workspace; a private one reaches only its owner's agents
    # (`only_owner_agents`), and only its owner sees it here.
    shared: bool
    only_owner_agents: bool
    has_scripts: bool = False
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


async def detach_rule(
    session: AsyncSession, room_store: RoomStore, room: Room, principal: Principal
) -> Callable[[Skill], bool]:
    """Whether `principal` may take a given skill off `room`: the rule the
    DELETE route authorizes by (the room policy's `skills` action, owning the
    skill counting while in the room), decided once for the room. Nobody,
    on a frozen or archived room: its skills don't change."""
    if read_only_state(room) is not None:
        return lambda _skill: False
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
    return lambda skill: (
        may_remove_any or (may_remove_own and owns(principal, skill.owner_id))
    )


async def bridge_names(session: AsyncSession, rooms: Iterable[Room]) -> dict[str, str]:
    """The name of the messaging app each room is on, by room id; a room on
    none is absent."""
    by_bridge: dict[str, list[str]] = {}
    for room in rooms:
        if room.bridge_id is not None:
            by_bridge.setdefault(room.bridge_id, []).append(room.id)
    if not by_bridge:
        return {}
    rows = await session.execute(
        select(CollaborationBridge.id, CollaborationBridge.display_name).where(
            CollaborationBridge.tenant_id == require_tenant_id(),
            CollaborationBridge.id.in_(list(by_bridge)),
        )
    )
    return {
        room_id: name
        for bridge_id, name in rows.all()
        for room_id in by_bridge.get(bridge_id, [])
    }


_FORMER_MEMBER = "a former member"


async def _people_names(session: AsyncSession, ids: set[str]) -> dict[str, str]:
    """Each person's name, as the Library words them: "a former member" for
    someone no longer in the workspace."""
    names = await _users.names_by_id(session, ids)
    staying = await _users.on_roster(session, require_tenant_id(), ids)
    return {
        user_id: (names.get(user_id) or _FORMER_MEMBER)
        if user_id in staying
        else _FORMER_MEMBER
        for user_id in ids
    }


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
    # A status is shown only for the viewer's own agents, and none at all in
    # an archived room: nobody else's rooms are read for it.
    yours = (
        [a.id for a in agents.values() if a.owner_id == user.id]
        if room.archived_at is None
        else []
    )
    inputs = await load_room_skill_inputs(session, yours)
    waiting = await agents_needing_device_update(session, list(agents))
    resolved = inputs.resolve()
    names = await _people_names(
        session,
        {a.skill.owner_id for a in attachments}
        | {a.attached_by for a in attachments if a.attached_by is not None},
    )
    may_detach = await detach_rule(session, room_store, room, principal)
    with_scripts = await _store.skills_with_scripts(
        session, [a.skill.id for a in attachments]
    )
    entries: list[RoomSkillEntry] = []
    for attachment in attachments:
        skill = attachment.skill
        can_detach = may_detach(skill)
        reach = [
            RoomSkillReach(
                agent_id=agent.id,
                agent_name=agent.name,
                display_name=agent.display_name,
                owner_id=agent.owner_id,
                status=(
                    (resolved.get(agent.id) or RoomSkillsResolution()).status.get(
                        (room.id, skill.id), "skill_unavailable"
                    )
                    if agent.owner_id == user.id
                    else None
                ),
                device_needs_update=agent.id in waiting,
            )
            for agent in sorted(agents.values(), key=lambda a: (a.name, a.id))
            # An archived room gives its agents nothing.
            if room.archived_at is None
        ]
        entries.append(
            RoomSkillEntry(
                id=skill.id,
                name=skill.slug,
                slug=skill.slug,
                title=skill.title,
                description=skill.description,
                owner=RoomSkillPerson(
                    id=skill.owner_id, name=names.get(skill.owner_id)
                ),
                shared=skill.read_visibility == "public",
                # Reaches only its owner's agents: private, or any skill
                # while the workspace's sharing is off.
                only_owner_agents=skill.read_visibility != "public" or not sharing_on,
                has_scripts=skill.id in with_scripts,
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
    except (SkillAttachConflictError, SkillAttachLimitError, RoomReadOnly) as exc:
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
    if skill is None or not can_read_skill(
        skill, user.id, sharing_on=await _store.sharing_on(session)
    ):
        # A skill the caller can't see isn't theirs to take off, and the
        # answer is the same whether it is on the room or not, nothing told,
        # so it says nothing of what is there (as `detach_skill_from_room`,
        # the agent tool, which looks only among what its owner may use).
        return
    try:
        removed = await detach_skill_from_room(
            session,
            room_id=room.id,
            skill_id=skill_id,
            detached_by_kind="user",
            telemetry=current_telemetry(),
        )
    except RoomReadOnly as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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
    slug: str
    title: str
    description: str
    owner: RoomSkillPerson
    shared: bool
    only_owner_agents: bool
    has_scripts: bool = False
    status: RoomSkillStatus


class AgentRoomSkills(BaseModel):
    """The skills one of the agent's rooms gives it, which it has only there."""

    room_id: str
    room_name: str
    # The messaging app the room is on, by name; None for a room on none.
    bridge: str | None = None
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
    names = await _people_names(session, {a.skill.owner_id for a in attachments})
    with_scripts = await _store.skills_with_scripts(
        session, [a.skill.id for a in attachments]
    )
    bridges = await bridge_names(session, rooms.values())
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
                slug=skill.slug,
                title=skill.title,
                description=skill.description,
                owner=RoomSkillPerson(
                    id=skill.owner_id, name=names.get(skill.owner_id)
                ),
                shared=skill.read_visibility == "public",
                only_owner_agents=skill.read_visibility != "public" or not sharing_on,
                has_scripts=skill.id in with_scripts,
                status=status,
            )
        )
    ordered = [
        rooms[rid] for rid in resolution.ranked if rid in by_room and rid in rooms
    ]
    return [
        AgentRoomSkills(
            room_id=room.id,
            room_name=room.name,
            bridge=bridges.get(room.id),
            skills=by_room[room.id],
        )
        for room in ordered
    ]


# ── A skill's rooms, from its page ───────────────────────────────────────────


class SkillRoom(BaseModel):
    """A room a skill is on, as the skill's page lists it."""

    id: str
    name: str
    bridge: str | None = None
    agents_count: int = 0
    # Whether the viewer may take the skill off this room (`detach_rule`).
    can_detach: bool = False
    # Whether an agent in the room needs its device updated before it gets
    # room skills. Never which.
    needs_update: bool = False


async def skill_rooms(
    session: AsyncSession, skill: Skill, user: User, is_admin: bool
) -> list[SkillRoom]:
    """The rooms `skill` is on that `user` may read, by name."""
    room_store = RoomStore()
    room_ids = await _store.room_ids_of_skill(session, skill.id)
    if not room_ids:
        return []
    principal = caller_principal(user, is_admin)
    readable = await readable_room_ids(session, room_store, principal)
    rooms = list(
        (
            await session.execute(
                select(Room).where(
                    Room.tenant_id == require_tenant_id(),
                    Room.id.in_([rid for rid in room_ids if rid in readable]),
                )
            )
        )
        .scalars()
        .all()
    )
    members = await room_store.agent_ids_by_room(session, [room.id for room in rooms])
    in_rooms = {agent_id for ids in members.values() for agent_id in ids}
    # A skill that reaches only its owner's agents (private, or sharing off)
    # waits on no one else's device.
    if skill.read_visibility != "public" or not await _store.sharing_on(session):
        in_rooms = set(
            (
                await session.execute(
                    select(Agent.id).where(
                        Agent.tenant_id == require_tenant_id(),
                        Agent.id.in_(list(in_rooms)),
                        Agent.owner_id == skill.owner_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    waiting = await agents_needing_device_update(session, in_rooms)
    bridges = await bridge_names(session, rooms)
    shown: list[SkillRoom] = []
    for room in sorted(rooms, key=lambda r: (r.name.lower(), r.id)):
        agents = members.get(room.id, [])
        may_detach = await detach_rule(session, room_store, room, principal)
        shown.append(
            SkillRoom(
                id=room.id,
                name=room.name,
                bridge=bridges.get(room.id),
                agents_count=len(agents),
                can_detach=may_detach(skill),
                # By device alone, of the agents the skill can reach.
                needs_update=any(agent_id in waiting for agent_id in agents),
            )
        )
    return shown


class SkillRoomCandidate(BaseModel):
    """A room the viewer may put the skill on, with why it may not go there."""

    id: str
    name: str
    bridge: str | None = None
    already_attached: bool = False
    # Another skill of its name is on the room, of those the viewer can read.
    has_same_slug: bool = False
    # The room holds as many skills as it may, whoever's they are: the attach
    # would be refused.
    at_skill_limit: bool = False


@router.get(
    "/skills/{skill_id}/room-candidates", response_model=list[SkillRoomCandidate]
)
async def list_skill_room_candidates(
    skill_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> list[SkillRoomCandidate]:
    """The active rooms where the caller may attach skills (their owner or
    a room admin), for a skill they may use. A same name is looked for only
    among skills the caller can read, so nothing they may not see is named;
    the room's limit counts every skill on it, as the attach does."""
    sharing_on = await _store.sharing_on(session)
    skill = await _store.get(session, skill_id)
    if skill is None or not can_read_skill(skill, user.id, sharing_on=sharing_on):
        raise HTTPException(status_code=404, detail="Skill not found")
    if skill.is_kept_copy:
        # As the attach refuses it.
        raise HTTPException(status_code=409, detail=str(KeptCopyNotAttachable()))
    principal = caller_principal(user, is_admin)
    # Never a read-only room (archived rooms aren't listed; frozen ones are
    # dropped here): the attach would refuse it.
    readable = [
        room
        for room in await room_store.list_readable(session, principal)
        if read_only_state(room) is None
    ]
    # The room's owner (or the operator) without asking who is in it; the
    # rest by one read of the rooms the caller is a room admin of.
    outside = [
        room
        for room in readable
        if room_policy.allows(RoomCaller(principal, in_room=False), room, "skills")
    ]
    owned = {room.id for room in outside}
    admin_of = await room_store.admin_room_ids(
        session, user.id, [room.id for room in readable if room.id not in owned]
    )
    rooms = outside + [
        room
        for room in readable
        if room.id in admin_of
        and room_policy.allows(
            RoomCaller(principal, in_room=True, room_admin=True), room, "skills"
        )
    ]
    if not rooms:
        return []
    on: dict[str, list[Skill]] = {}
    held: dict[str, int] = {}
    for attachment in await _store.list_room_attachments(
        session, [room.id for room in rooms]
    ):
        # Every skill counts toward the room's limit, as the attach counts
        # them (a number names nothing); only those the caller can read are
        # looked at for a name.
        held[attachment.room_id] = held.get(attachment.room_id, 0) + 1
        if can_read_skill(attachment.skill, user.id, sharing_on=sharing_on):
            on.setdefault(attachment.room_id, []).append(attachment.skill)
    limit = get_skill_limits().max_skills_per_room
    bridges = await bridge_names(session, rooms)
    return [
        SkillRoomCandidate(
            id=room.id,
            name=room.name,
            bridge=bridges.get(room.id),
            already_attached=any(s.id == skill.id for s in on.get(room.id, [])),
            has_same_slug=any(
                s.slug == skill.slug and s.id != skill.id for s in on.get(room.id, [])
            ),
            at_skill_limit=held.get(room.id, 0) >= limit,
        )
        for room in sorted(rooms, key=lambda r: (r.name.lower(), r.id))
    ]

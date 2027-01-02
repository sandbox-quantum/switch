"""Agent tools for skills on a room, and what an agent is told of a room's skills.

`attach_skill_to_room` and `detach_skill_from_room` change a room's skills on
the agent's owner's behalf, and only at the owner's own request, under the
same room rule and the same read check as a person: room owner or room admin,
with any skill the owner may use, a workspace-shared one included (a kept copy
never); a skill's owner in the room may take their own off. No approval step:
a room's skills are its admins' to choose.

What an agent is told of a room's skills (`connect_to_room`,
`get_room_detail`, `read_skill`) is `skills_service.room_skill_index` and
`room_skill_content`.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import gated_operation
from switch_core.bridges.agent.operations.skills import (
    SKILL_LIBRARY_OPERATIONS,
    _load_caller_agent,
    _require_owner_turn,
    _require_skills_enabled,
)
from switch_core.db.models import Agent, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_store import KeptCopyNotAttachable, SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.room_read_only import require_postable
from switch_core.room_skill_notices import tell_room_skill_change
from switch_core.skill_access import can_read_skill
from switch_core.skill_validation import validate_skill_name
from switch_core.skills_service import (
    AttachRoomNotFound,
    SkillAttachConflictError,
    SkillAttachLimitError,
    SkillNotReadable,
    agents_needing_device_update,
    room_agent_ids,
)
from switch_core.skills_service import (
    attach_skill_to_room as put_skill_on_room,
)
from switch_core.skills_service import (
    detach_skill_from_room as take_skill_off_room,
)

_STORE = SkillStore()


async def _room_and_caller(
    session: AsyncSession, room_id: str | None
) -> tuple[str, Any, str]:
    """The room the call is about (the connected one by default), the calling
    agent, and its owner, once the owner is known to have asked."""
    protocol = get_protocol()
    caller = await _load_caller_agent(session, get_agent_id())
    owner_id, _owner = await _require_owner_turn(protocol, session, caller, "change")
    target = room_id.strip() if room_id and room_id.strip() else None
    return target or await require_connected_room(), caller, owner_id


def _actor_label(agent: Any) -> str:
    return str(agent.display_name or agent.name)


async def _refuse_others_skill_with_files(
    session: AsyncSession, skill_id: str, owner_id: str
) -> None:
    """Another member's shared skill with files (scripts, say) goes on a room
    only from its owner's hand in the app. Attaching one to an agent waits
    for its owner's approval (`hold_shared_extra_files`); on a room it would
    reach every agent there at once, so an agent may not do it at all. One
    the owner can't use falls through, to be refused as not found."""
    skill = await _STORE.get(session, skill_id)
    if (
        skill is None
        or skill.owner_id == owner_id
        or not can_read_skill(
            skill, owner_id, sharing_on=await _STORE.sharing_on(session)
        )
    ):
        return
    if (await _STORE.load_bundle(session, skill)).files:
        raise PermissionError(
            f"{skill.slug!r} is another member's shared skill with files of "
            "its own (scripts, say), and an agent can't put one of those on a "
            "room. Your owner can, from the room's Resources tab in Switch."
        )


@gated_operation(SKILL_LIBRARY_OPERATIONS)
async def attach_skill_to_room(
    name: str | None = None,
    skill_id: str | None = None,
    room_id: str | None = None,
) -> dict[str, Any]:
    """Attach a skill your owner may use to a room, so every agent there whose owner may use it gets it.

    Owner-only: only your owner may ask you to. Your owner must be the room's
    owner or one of its room admins. Pass `name` for a skill in your owner's
    own Library, or `skill_id` for any skill they may use, a workspace-shared
    one included (`list_skills(scope="shared")`). A shared skill reaches every
    agent in the room whose owner may use it; a private one only your owner's
    agents. Switch tells the room (a private skill is not named). An agent's
    own skill of the same name wins over the room's for that agent. Another
    member's shared skill with files of its own (scripts, say) is refused;
    your owner can put one on in Switch. Another member's shared skill can
    change later, scripts included: the room's agents that may use it get
    the changes with nothing to approve, as when it is attached to an agent.

    Args:
        name: Short name (slug) of a skill in your owner's Library. Mutually
            exclusive with `skill_id`.
        skill_id: ID of a skill your owner may use. Mutually exclusive with
            `name`.
        room_id: The room to attach it to. Defaults to the room you are
            connected to.

    Returns:
        `{name, room_id, attached: true}`, with a `note` when the skill is
        another member's (later changes reach the room unapproved), plus
        `already_attached: true` when
        it was on the room already. `needs_update` names your owner's agents
        in the room whose machine must be updated before they can use room
        skills, and `others_needing_update` counts anyone else's (never
        named).
    """
    has_name = bool(name and name.strip())
    has_id = bool(skill_id and skill_id.strip())
    if has_name == has_id:
        raise ValueError(
            "Pass either 'name' (for your owner's Library) or 'skill_id', "
            "not both or neither."
        )
    slug = validate_skill_name(name) if has_name and name is not None else None
    protocol = get_protocol()
    _require_skills_enabled(protocol)
    async with tenant_session(protocol.session_factory, require_tenant_id()) as session:
        room_id, caller, owner_id = await _room_and_caller(session, room_id)
        room = await protocol.require_room_skills_action(session, caller.id, room_id)
        require_postable(room)
        if slug is not None:
            own = await _STORE.get_by_owner_slug(session, owner_id, slug)
            if own is None or own.is_kept_copy:
                raise ValueError(
                    f"Skill {slug!r} not found in your owner's Library. To attach "
                    "a skill someone shares, pass its 'skill_id' from "
                    "list_skills(scope='shared')."
                )
            wanted = own.id
        else:
            assert skill_id is not None
            wanted = skill_id.strip()
        label = slug if slug is not None else wanted
        await _refuse_others_skill_with_files(session, wanted, owner_id)
        try:
            skill, added = await put_skill_on_room(
                session,
                user_id=owner_id,
                room_id=room.id,
                skill_id=wanted,
                attached_by_kind="agent",
                telemetry=protocol.telemetry,
                store=_STORE,
            )
        except (SkillNotReadable, AttachRoomNotFound) as exc:
            raise ValueError(f"Skill {label!r} not found.") from exc
        except (
            KeptCopyNotAttachable,
            SkillAttachConflictError,
            SkillAttachLimitError,
        ) as exc:
            raise ValueError(str(exc)) from exc
        await session.commit()
        needs_update, others_needing_update = await _needs_update(
            session, room.id, owner_id
        )
        private, for_whom = await _told_as(session, skill, owner_id)
    if added:
        await tell_room_skill_change(
            protocol.client_lifecycle,
            room,
            actor=_actor_label(caller),
            skill=skill,
            added=True,
            private=private,
            for_whom=for_whom,
        )
    result: dict[str, Any] = {"name": skill.slug, "room_id": room.id, "attached": True}
    if skill.owner_id != owner_id:
        result["note"] = (
            "Shared by another member. Any later changes the owner or their "
            "agents save to this skill, scripts included, reach the agents in "
            "this room that may use it automatically, with nothing to approve."
        )
    if not added:
        result["already_attached"] = True
    if needs_update:
        result["needs_update"] = needs_update
    if others_needing_update:
        result["others_needing_update"] = others_needing_update
    return result


@gated_operation(SKILL_LIBRARY_OPERATIONS)
async def detach_skill_from_room(
    name: str | None = None,
    skill_id: str | None = None,
    room_id: str | None = None,
) -> dict[str, Any]:
    """Take a skill off a room.

    Owner-only: only your owner may ask you to. Your owner must be the room's
    owner or one of its room admins, or own the skill and be in the room.

    Args:
        name: The skill's short name (slug), as the room lists it. Mutually
            exclusive with `skill_id`.
        skill_id: The skill's ID, as attach takes it. Mutually exclusive with
            `name`.
        room_id: The room to take it off. Defaults to the room you are
            connected to.

    Returns:
        `{name, room_id, detached}`; `detached` is false when no such skill
        your owner can see was on the room.
    """
    has_name = bool(name and name.strip())
    has_id = bool(skill_id and skill_id.strip())
    if has_name == has_id:
        raise ValueError(
            "Pass either 'name' or 'skill_id' of the skill on the room, not both "
            "or neither."
        )
    slug = validate_skill_name(name) if has_name and name is not None else None
    wanted_id = skill_id.strip() if has_id and skill_id is not None else None
    protocol = get_protocol()
    _require_skills_enabled(protocol)
    async with tenant_session(protocol.session_factory, require_tenant_id()) as session:
        room_id, caller, owner_id = await _room_and_caller(session, room_id)
        sharing_on = await _STORE.sharing_on(session)
        # Only a skill the owner may read can be named here: someone else's
        # private skill on the room stays unnamed, and untouchable by name.
        found = next(
            (
                a.skill
                for a in await _STORE.list_room_attachments(session, [room_id])
                if (
                    a.skill.slug == slug
                    if slug is not None
                    else a.skill.id == wanted_id
                )
                and can_read_skill(a.skill, owner_id, sharing_on=sharing_on)
            ),
            None,
        )
        room = await protocol.require_room_skills_action(
            session,
            caller.id,
            room_id,
            owns_target=found is not None and found.owner_id == owner_id,
        )
        # Read-only, whether or not the skill is there to take off.
        require_postable(room)
        removed = found is not None and await take_skill_off_room(
            session,
            room_id=room.id,
            skill_id=found.id,
            detached_by_kind="agent",
            telemetry=protocol.telemetry,
            store=_STORE,
        )
        await session.commit()
        private, for_whom = (
            await _told_as(session, found, owner_id)
            if found is not None
            else (False, None)
        )
    if removed and found is not None:
        await tell_room_skill_change(
            protocol.client_lifecycle,
            room,
            actor=_actor_label(caller),
            skill=found,
            added=False,
            private=private,
            for_whom=for_whom,
        )
    shown = found.slug if found is not None else (slug or wanted_id)
    return {"name": shown, "room_id": room.id, "detached": bool(removed)}


async def _told_as(
    session: AsyncSession, skill: Any, owner_id: str
) -> tuple[bool, str | None]:
    """Whether the room is told the skill is private, and whose agents it is
    for: the agent's owner's, named, when the skill is theirs."""
    private = skill.read_visibility != "public" or not await _STORE.sharing_on(session)
    if skill.owner_id != owner_id:
        return private, None
    names = await UserStore().names_by_id(session, {owner_id})
    return private, f"{names.get(owner_id) or 'their owner'}'s agents"


async def _needs_update(
    session: AsyncSession, room_id: str, owner_id: str
) -> tuple[list[str], int]:
    """The room's agents on a device that doesn't take room skills yet, by
    the device alone and never by what any skill does to them: `owner_id`'s
    by name, and how many of anyone else's (as the screens say it)."""
    waiting = await agents_needing_device_update(
        session, await room_agent_ids(session, room_id)
    )
    if not waiting:
        return [], 0
    rows = (
        await session.execute(
            select(Agent.name, Agent.owner_id).where(
                Agent.tenant_id == require_tenant_id(), Agent.id.in_(list(waiting))
            )
        )
    ).all()
    mine = sorted(name for name, owner in rows if owner == owner_id)
    return mine, len(rows) - len(mine)


__all__ = ["attach_skill_to_room", "detach_skill_from_room"]

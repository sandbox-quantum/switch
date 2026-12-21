"""Shared Library skill attachment rules and controller change notifications.

The notifications go through `skill_delivery`, which holds the one registered
notifier; this module keeps the signatures the agent tools and routes use.

Used by gateway routes and agent MCP skill tools so every path enforces the
same built-in name clash check, per-agent skill cap, revision bump, and
controller nudge behaviour.
"""

from __future__ import annotations

import dataclasses
import hashlib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import skill_delivery
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentDefinition,
    Room,
    Skill,
    require_tenant_id,
    room_agents,
)
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.skill_store import (
    KeptCopyNotAttachable,
    SkillBundle,
    SkillStore,
    built_in_skill_names,
)
from switch_core.feature_flags import skills_enabled
from switch_core.room_skills import (
    Delivery,
    RoomAttachments,
    RoomSkill,
    RoomSkillsResolution,
    RoomSkillStatus,
    resolve_room_skills,
)
from switch_core.skill_access import can_read_skill
from switch_core.skill_delivery import (
    SkillsChangeNotifier as SkillsChangeNotifier,
)
from switch_core.skill_delivery import (
    set_skills_change_notifier as set_skills_change_notifier,
)
from switch_core.skill_limits import get_skill_limits
from switch_core.skill_validation import (
    compute_skill_bundle_sha256,
    is_executable_skill_file,
    merge_assignment_skills,
)
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.skills import (
    report_skill_attached,
    report_skill_attached_to_room,
    report_skill_created,
    report_skill_detached,
    report_skill_detached_from_room,
    report_skill_updated,
)

_SKILL_STORE = SkillStore()
_DEFINITION_STORE = AgentDefinitionStore()


class SkillAttachConflictError(ValueError):
    """Raised when attaching a Library skill clashes with the name of a built-in
    skill or of another skill already on the agent."""


class SkillAttachLimitError(ValueError):
    """Raised when attaching a Library skill would exceed MAX_SKILLS."""


class AttachAgentNotFound(LookupError):
    """Raised when the target agent does not exist in the current tenant."""


class AttachNotAgentOwner(PermissionError):
    """Raised when the acting user does not own the target agent."""


class SkillNotReadable(LookupError):
    """Raised when the skill does not exist or the acting user may not read it."""


class AttachRoomNotFound(LookupError):
    """Raised when the room does not exist in the current tenant."""


class SharedSkillHoldRequiredError(ValueError):
    """Raised when attaching another member's shared skill with extra files
    must be held for explicit owner approval first."""

    def __init__(
        self,
        *,
        skill: Skill,
        files: list[str],
        attach_digest: str,
        has_scripts: bool,
    ) -> None:
        self.skill = skill
        self.files = files
        self.attach_digest = attach_digest
        self.has_scripts = has_scripts
        super().__init__(
            f"Skill {skill.slug!r} is shared by another member and includes "
            "files besides SKILL.md; owner approval is required."
        )


class SharedSkillChangedError(ValueError):
    """Raised at confirmation time when a shared skill changed since the
    approval notice was posted."""


def skill_attach_digest(
    *, slug: str, title: str, description: str, content: str, files: Mapping[str, str]
) -> str:
    """Deterministic SHA-256 digest of a skill's slug, title, description,
    SKILL.md content, and extra files (paths and contents)."""
    bundle_sha = compute_skill_bundle_sha256(content, dict(files))
    return hashlib.sha256(
        f"{slug}\0{title}\0{description}\0{bundle_sha}".encode()
    ).hexdigest()


async def notify_agent_skills_changed(
    session: AsyncSession, agent_ids: list[str]
) -> dict[str, int]:
    """Bump managed agent definitions and controller revisions before commit."""
    return await skill_delivery.notify_agent_skills_changed(
        session, require_tenant_id(), agent_ids
    )


def nudge_after_commit(
    revisions: dict[str, int], *, tenant_id: str | None = None
) -> None:
    skill_delivery.nudge_controllers(
        tenant_id if tenant_id is not None else require_tenant_id(), revisions
    )


async def store_new_skill(
    session: AsyncSession,
    skill: Skill,
    *,
    content: str,
    files: dict[str, str] | None = None,
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
) -> SkillBundle:
    """Create a skill with its files and schedule `skill_created` on commit."""
    bundle = await store.create_with_files(session, skill, content=content, files=files)
    report_skill_created(
        session,
        telemetry,
        bundle.skill,
        file_count=bundle.file_count,
        file_paths=bundle.files,
    )
    return bundle


async def store_skill_changes(
    session: AsyncSession,
    skill_id: str,
    *,
    slug: str | None = None,
    title: str | None = None,
    description: str | None = None,
    content: str | None = None,
    files: dict[str, str] | None = None,
    source_kind: str | None = None,
    imported_content_sha256: str | None = None,
    imported_at: datetime | None = None,
    update_source: bool = False,
    change: Literal["edit", "reimport"],
    updated_by_kind: Literal["user", "agent"],
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
) -> SkillBundle:
    """Update an existing skill and schedule `skill_updated` on commit."""
    bundle = await store.update_fields(
        session,
        skill_id,
        slug=slug,
        title=title,
        description=description,
        content=content,
        files=files,
        source_kind=source_kind,
        imported_content_sha256=imported_content_sha256,
        imported_at=imported_at,
        update_source=update_source,
    )
    report_skill_updated(
        session,
        telemetry,
        bundle.skill,
        change=change,
        updated_by_kind=updated_by_kind,
    )
    return bundle


async def check_attach_skill_to_agent(
    session: AsyncSession,
    agent_id: str,
    skill: Skill,
    *,
    store: SkillStore = _SKILL_STORE,
    definition_store: AgentDefinitionStore = _DEFINITION_STORE,
) -> bool:
    """Validate whether `skill` can be attached to `agent_id`.

    Returns True if a new attachment would be added, False if already attached.
    Raises SkillAttachConflictError, SkillAttachLimitError or
    KeptCopyNotAttachable if refused.
    """
    # Everything attached, hidden by sharing off or not: the limit and the
    # short names have to hold when sharing is turned back on.
    existing = await store.list_agent_skills(session, agent_id, sharing_on=True)
    if any(s.id == skill.id for s in existing):
        return False
    if skill.is_kept_copy:
        raise KeptCopyNotAttachable
    # Two people's skills can share a short name; one agent can't have both,
    # and neither may silently replace the other.
    if any(s.slug == skill.slug for s in existing):
        raise SkillAttachConflictError(
            f"This agent already has a skill called '{skill.slug}'."
        )

    def_row = await definition_store.get_for_agent(
        session, require_tenant_id(), agent_id
    )
    system_names = built_in_skill_names(
        def_row.definition if def_row is not None else None
    )
    if skill.slug in system_names:
        raise SkillAttachConflictError(
            f"This agent already has a built-in skill named '{skill.slug}'"
        )
    max_skills = get_skill_limits().max_skills_per_agent
    combined_names = system_names | {s.slug for s in existing} | {skill.slug}
    if len(combined_names) > max_skills:
        noun = "skill" if max_skills == 1 else "skills"
        raise SkillAttachLimitError(
            f"An agent can have at most {max_skills} {noun} total "
            "(including built-in template skills)"
        )
    return True


async def attach_skill_to_agent_checked(
    session: AsyncSession,
    agent_id: str,
    skill: Skill,
    *,
    store: SkillStore = _SKILL_STORE,
    definition_store: AgentDefinitionStore = _DEFINITION_STORE,
) -> bool:
    """Attach `skill` to `agent_id`, locking Agent then Skill (`FOR UPDATE`) and
    enforcing built-in name clash and `max_skills_per_agent`.

    Returns True when a new link was created, False when already attached.
    """
    tenant_id = require_tenant_id()
    # Lock Agent then Skill in consistent order to prevent concurrent attach
    # races over max_skills_per_agent or delete/attach races.
    locked_agent = (
        await session.execute(
            select(Agent)
            .where(Agent.tenant_id == tenant_id, Agent.id == agent_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if locked_agent is None:
        raise ValueError(f"Agent not found: {agent_id}")
    if skill.is_kept_copy:
        # Decided before any skill lock: a kept copy is never attached anew,
        # and locking it here would take a copy before the originals.
        if await store.is_attached(session, agent_id, skill.id):
            return False
        raise KeptCopyNotAttachable
    locked_skill = (
        await session.execute(
            select(Skill)
            .where(Skill.tenant_id == tenant_id, Skill.id == skill.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if locked_skill is None:
        raise ValueError(f"Skill not found: {skill.id}")
    # The agent's kept copies after it and the skill: a share moving the
    # agent off one of them at this moment then lands before the name check
    # below, or waits for this attach and sees what it added.
    await store.lock_kept_copies(session, agent_id)

    would_add = await check_attach_skill_to_agent(
        session,
        agent_id,
        locked_skill,
        store=store,
        definition_store=definition_store,
    )
    if not would_add:
        return False
    return await store.attach_to_agent(session, agent_id, locked_skill.id)


async def attach_skill_for_user(
    session: AsyncSession,
    *,
    user_id: str,
    agent_id: str,
    skill_id: str,
    attached_by_kind: Literal["user", "agent"],
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
    definition_store: AgentDefinitionStore = _DEFINITION_STORE,
    hold_shared_extra_files: bool = False,
    expected_digest: str | None = None,
) -> tuple[Skill, bool]:
    """Attach `skill_id` to `agent_id` for `user_id` under the full lock order.

    Locks the workspace sharing switch (`FOR SHARE`), then the Agent row
    (`FOR UPDATE`, checking ownership), then the Skill row (`FOR UPDATE`,
    checking `can_read_skill`), then runs `attach_skill_to_agent_checked`.
    Returns `(locked_skill, added)`.
    """
    tenant_id = require_tenant_id()
    # The workspace's sharing switch first (FOR SHARE): one being flipped
    # at the same moment either waits for this attach or is seen by it.
    sharing_on = await store.sharing_on(session, lock=True)
    # Lock the Agent row first to serialize concurrent attaches against
    # max_skills_per_agent, then lock the Skill row to serialize against delete.
    locked_agent = (
        await session.execute(
            select(Agent)
            .where(Agent.id == agent_id, Agent.tenant_id == tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if locked_agent is None:
        raise AttachAgentNotFound("Agent not found")
    if locked_agent.owner_id != user_id:
        raise AttachNotAgentOwner("Only the agent's owner can manage its skills")
    # A kept copy is decided before any skill lock, so this never takes a
    # copy ahead of the originals: it is never attached anew.
    unlocked = await store.get(session, skill_id)
    if unlocked is not None and unlocked.is_kept_copy:
        if not can_read_skill(unlocked, user_id, sharing_on=sharing_on):
            raise SkillNotReadable("Skill not found")
        if not await store.is_attached(session, agent_id, unlocked.id):
            raise KeptCopyNotAttachable
        return unlocked, False
    # Whether the caller may use the skill is read once its row is locked:
    # an owner who stops sharing it takes the same lock, so this attach
    # either lands first and is given a kept copy, or finds it private.
    locked_skill = await store.get(session, skill_id, for_update=True)
    if locked_skill is None or not can_read_skill(
        locked_skill, user_id, sharing_on=sharing_on
    ):
        raise SkillNotReadable("Skill not found")
    if expected_digest is not None:
        existing = await store.list_agent_skills(session, agent_id, sharing_on=True)
        if any(s.id == locked_skill.id for s in existing):
            return locked_skill, False
        bundle = await store.load_bundle(session, locked_skill)
        current_digest = skill_attach_digest(
            slug=locked_skill.slug,
            title=locked_skill.title,
            description=locked_skill.description,
            content=bundle.content,
            files=bundle.files,
        )
        if current_digest != expected_digest:
            raise SharedSkillChangedError(
                "This shared skill changed after the request was made, so "
                "nothing was attached. Review the updated skill and ask the "
                "agent again if you still want it."
            )
    elif hold_shared_extra_files and locked_skill.owner_id != user_id:
        would_add = await check_attach_skill_to_agent(
            session,
            agent_id,
            locked_skill,
            store=store,
            definition_store=definition_store,
        )
        if not would_add:
            return locked_skill, False
        bundle = await store.load_bundle(session, locked_skill)
        extra_files = sorted(bundle.files.keys())
        if extra_files:
            has_scripts = any(is_executable_skill_file(p) for p in extra_files)
            raise SharedSkillHoldRequiredError(
                skill=locked_skill,
                files=extra_files,
                attach_digest=skill_attach_digest(
                    slug=locked_skill.slug,
                    title=locked_skill.title,
                    description=locked_skill.description,
                    content=bundle.content,
                    files=bundle.files,
                ),
                has_scripts=has_scripts,
            )
    added = await attach_skill_to_agent_checked(
        session,
        agent_id,
        locked_skill,
        store=store,
        definition_store=definition_store,
    )
    if added:
        report_skill_attached(
            session,
            telemetry,
            agent=locked_agent,
            skill=locked_skill,
            attached_by_kind=attached_by_kind,
        )
    return locked_skill, added


async def remove_skill_from_agent(
    session: AsyncSession,
    agent: Agent,
    skill_id: str,
    *,
    detached_by_kind: Literal["user", "agent"],
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
) -> bool:
    """Detach `skill_id` from `agent` and schedule `skill_detached` on commit."""
    removed = await store.detach_from_agent(session, agent.id, skill_id)
    if removed:
        report_skill_detached(
            session,
            telemetry,
            agent=agent,
            detached_by_kind=detached_by_kind,
        )
    return removed


# ── Skills on rooms ────────────────────────────────────────────────────────


async def room_agent_ids(session: AsyncSession, room_id: str) -> list[str]:
    """The agents in the room, whose delivery a change to its skills moves."""
    rows = await session.execute(
        select(room_agents.c.agent_id)
        .where(
            room_agents.c.tenant_id == require_tenant_id(),
            room_agents.c.room_id == room_id,
        )
        .order_by(room_agents.c.agent_id.asc())
    )
    return [row[0] for row in rows.all()]


async def attach_skill_to_room(
    session: AsyncSession,
    *,
    user_id: str,
    room_id: str,
    skill_id: str,
    attached_by_kind: Literal["user", "agent"],
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
) -> tuple[Skill, bool]:
    """Put `skill_id` on the room for `user_id`, who may use it. Returns
    `(skill, added)`; `added` is False when it was already there.

    Whether `user_id` may change the room's skills is the caller's (the room
    policy's `skills` action). Here, under the locks: the skill is one the
    caller may use and not a kept copy, the room has no other skill of its
    name that the caller may read, and it isn't full. Locks the workspace's sharing switch (`FOR
    SHARE`), then the room, then the skill, the order every room-skill path
    takes; never an agent row. The room's agents are re-synced when this
    commits.
    """
    tenant_id = require_tenant_id()
    sharing_on = await store.sharing_on(session, lock=True)
    room = (
        await session.execute(
            select(Room)
            .where(Room.tenant_id == tenant_id, Room.id == room_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if room is None:
        raise AttachRoomNotFound("Room not found")
    # A kept copy is decided before any skill lock, as for an agent: it is
    # never attached anew, and locking it would take a copy before originals.
    unlocked = await store.get(session, skill_id)
    if unlocked is None or not can_read_skill(unlocked, user_id, sharing_on=sharing_on):
        raise SkillNotReadable("Skill not found")
    if unlocked.is_kept_copy:
        raise KeptCopyNotAttachable
    # Whether the caller may use it is read again once its row is locked: an
    # owner who stops sharing it takes the same lock.
    skill = await store.get(session, skill_id, for_update=True)
    if skill is None or not can_read_skill(skill, user_id, sharing_on=sharing_on):
        raise SkillNotReadable("Skill not found")
    on_room = await store.list_room_attachments(session, [room_id])
    if any(a.skill.id == skill.id for a in on_room):
        return skill, False
    # Only a skill the caller may read blocks the name: a private one of
    # someone else's stays unnamed to them, and the resolver settles, agent by
    # agent, which of two same-name skills each gets (the earlier one).
    if any(
        a.skill.slug == skill.slug
        and can_read_skill(a.skill, user_id, sharing_on=sharing_on)
        for a in on_room
    ):
        raise SkillAttachConflictError(
            f"This room already has a skill named '{skill.slug}'."
        )
    limit = get_skill_limits().max_skills_per_room
    if len(on_room) >= limit:
        raise SkillAttachLimitError(
            f"This room has {limit} skills, the most it can have; remove one first."
        )
    added = await store.attach_to_room(session, room_id, skill.id, user_id)
    if added:
        report_skill_attached_to_room(
            session,
            telemetry,
            skill=skill,
            attached_by=user_id,
            attached_by_kind=attached_by_kind,
        )
        await skill_delivery.restart_agents_on_commit(
            session, tenant_id, await room_agent_ids(session, room_id)
        )
    return skill, added


async def detach_skill_from_room(
    session: AsyncSession,
    *,
    room_id: str,
    skill_id: str,
    detached_by_kind: Literal["user", "agent"],
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
) -> bool:
    """Take `skill_id` off the room. False when it wasn't on it. Whether the
    caller may is theirs to check; the room's agents are re-synced when this
    commits."""
    removed = await store.detach_from_room(session, room_id, skill_id)
    if removed:
        report_skill_detached_from_room(
            session, telemetry, detached_by_kind=detached_by_kind
        )
        await skill_delivery.restart_agents_on_commit(
            session, require_tenant_id(), await room_agent_ids(session, room_id)
        )
    return removed


ROOM_SKILLS_FEATURE = "skills.rooms"


@dataclass(frozen=True, slots=True)
class _AgentRoomInputs:
    owner_id: str | None
    own_names: frozenset[str]
    own_ids: frozenset[str]
    delivery: Delivery
    rooms: list[RoomAttachments]


@dataclass(frozen=True, slots=True)
class RoomSkillInputs:
    """What `resolve_room_skills` needs for some agents, read once."""

    sharing_on: bool
    agents: dict[str, _AgentRoomInputs]

    def resolve(
        self, *, used_now: Mapping[str, datetime] | None = None
    ) -> dict[str, RoomSkillsResolution]:
        """Each agent's resolution; `used_now` (room id -> when) stands in for
        when it last used those rooms, as a write about to be made would."""
        limits = get_skill_limits()
        return {
            agent_id: resolve_room_skills(
                owner_id=inputs.owner_id,
                sharing_on=self.sharing_on,
                own_skill_names=inputs.own_names,
                own_skill_ids=inputs.own_ids,
                rooms=[
                    dataclasses.replace(room, used_at=used_now[room.room_id])
                    if used_now and room.room_id in used_now
                    else room
                    for room in inputs.rooms
                ],
                limits=limits,
                delivery=inputs.delivery,
            )
            for agent_id, inputs in self.agents.items()
        }


async def load_room_skill_inputs(
    session: AsyncSession,
    agent_ids: Collection[str],
    *,
    store: SkillStore = _SKILL_STORE,
    with_content: bool = True,
) -> RoomSkillInputs:
    """Read what deciding `agent_ids`' room skills needs. Without content,
    no skill file is read: enough to say which skills each agent gets, not
    what is in them, nor whether the server can load them."""
    tenant_id = require_tenant_id()
    sharing_on = await store.sharing_on(session)
    in_rooms = (
        await store.room_bundles_for_agents(
            session, agent_ids, sharing_on=sharing_on, with_content=with_content
        )
        if agent_ids
        else {}
    )
    if not in_rooms:
        return RoomSkillInputs(sharing_on=sharing_on, agents={})
    ids = list(in_rooms)
    owners: dict[str, str | None] = {
        agent_id: owner_id
        for agent_id, owner_id in (
            await session.execute(
                select(Agent.id, Agent.owner_id).where(
                    Agent.tenant_id == tenant_id, Agent.id.in_(ids)
                )
            )
        ).all()
    }
    managed = {
        agent_id: (definition, features)
        for agent_id, definition, features in (
            await session.execute(
                select(
                    AgentDefinition.agent_id,
                    AgentDefinition.definition,
                    AgentController.features,
                )
                .outerjoin(
                    AgentController,
                    (AgentController.id == AgentDefinition.controller_id)
                    & (AgentController.tenant_id == AgentDefinition.tenant_id),
                )
                .where(
                    AgentDefinition.tenant_id == tenant_id,
                    AgentDefinition.agent_id.in_(ids),
                )
            )
        ).all()
    }
    attached = await store.usable_attachments_by_agent(
        session, ids, sharing_on=sharing_on
    )
    agents: dict[str, _AgentRoomInputs] = {}
    for agent_id in ids:
        definition, features = managed.get(agent_id, (None, None))
        own_attached = attached.get(agent_id, [])
        own = merge_assignment_skills(
            [s for s in (definition or {}).get("skills") or [] if isinstance(s, dict)],
            [{"name": slug, "content": ""} for _, slug in own_attached],
        )
        own_names = frozenset(str(entry["name"]) for entry in own)
        delivery: Delivery
        if agent_id not in managed:
            delivery = "unmanaged"
        elif ROOM_SKILLS_FEATURE in (features or []):
            delivery = "current"
        else:
            delivery = "needs_update"
        agents[agent_id] = _AgentRoomInputs(
            owner_id=owners.get(agent_id),
            own_names=own_names,
            own_ids=frozenset(sid for sid, slug in own_attached if slug in own_names),
            delivery=delivery,
            rooms=in_rooms[agent_id],
        )
    return RoomSkillInputs(sharing_on=sharing_on, agents=agents)


async def resolve_agents_room_skills(
    session: AsyncSession,
    agent_ids: Collection[str],
    *,
    store: SkillStore = _SKILL_STORE,
) -> dict[str, RoomSkillsResolution]:
    """What each of `agent_ids` is sent of its rooms' skills, and why not the
    rest (`room_skills.resolve_room_skills`), as the assignment, the room's
    list and the agent's page all see it. An agent in no room with skills is
    absent.

    How each agent receives them: a managed agent whose device lists
    `skills.rooms` is `current`, one whose device doesn't `needs_update`, and
    an agent Switch doesn't run `unmanaged`.
    """
    return (await load_room_skill_inputs(session, agent_ids, store=store)).resolve()


# What an agent gets of a room skill: loaded on its device, waiting for one,
# or readable through `read_skill`.
_GETS = frozenset({"sent", "device_needs_update", "device_problem", "index_only"})


async def room_skill_index(
    session: AsyncSession, agent_id: str, room_id: str, *, flags: Mapping[str, bool]
) -> list[dict[str, Any]] | None:
    """The room's skills as the calling agent is told of them: name and
    description of each it gets, and of each it has its own skill of that
    name for (`yours_instead`). None with skills off, so the payload leaves
    the key out. A skill its owner may not use is never named."""
    if not skills_enabled(flags):
        return None
    resolution = (await resolve_agents_room_skills(session, [agent_id])).get(agent_id)
    if resolution is None:
        return []
    index: list[dict[str, Any]] = []
    for attachment in await _SKILL_STORE.list_room_attachments(session, [room_id]):
        status = resolution.status.get((room_id, attachment.skill.id))
        entry = {
            "name": attachment.skill.slug,
            "description": attachment.skill.description,
        }
        if status in _GETS:
            index.append(entry)
        elif status == "own_skill_same_name":
            index.append({**entry, "yours_instead": True})
    return index


async def room_skill_content(
    session: AsyncSession, agent_id: str, room_id: str, slug: str
) -> dict[str, Any] | None:
    """The skill named `slug` that the agent gets in the room, as it gets it
    (`name`, `content`, `files`), or None."""
    sharing_on = await _SKILL_STORE.sharing_on(session)
    rooms = await _SKILL_STORE.room_bundles_for_agents(
        session, [agent_id], sharing_on=sharing_on
    )
    resolution = (await resolve_agents_room_skills(session, [agent_id])).get(agent_id)
    if resolution is None:
        return None
    for room in rooms.get(agent_id, []):
        if room.room_id != room_id:
            continue
        for skill in room.skills:
            if (
                skill.name == slug
                and skill.wire is not None
                and resolution.status.get((room_id, skill.skill_id)) in _GETS
            ):
                return dict(skill.wire)
    return None


#: A connect writes when the agent last used a room at most this often, so
#: connects stay cheap; the ranking it feeds is by the minute, not the second.
ROOM_USE_WRITE_EVERY = timedelta(minutes=10)


async def note_rooms_used(
    session: AsyncSession, agent_id: str, room_ids: Collection[str]
) -> None:
    """The agent has just connected to `room_ids`: write when, where it is
    unset or more than `ROOM_USE_WRITE_EVERY` old, for the most-recently-used
    ranking of its rooms' skills.

    An agent past either count (rooms with skills, or room skills) gets its
    rooms' skills from the most recently used; when this write changes which
    rooms are inside, the agent is re-synced in this same transaction. Below
    both counts nothing it gets changes, and nothing is re-synced. The caller
    commits.
    """
    if not room_ids:
        return
    tenant_id = require_tenant_id()
    now = datetime.now(UTC)
    stale = list(
        (
            await session.execute(
                select(room_agents.c.room_id).where(
                    room_agents.c.tenant_id == tenant_id,
                    room_agents.c.agent_id == agent_id,
                    room_agents.c.room_id.in_(list(room_ids)),
                    or_(
                        room_agents.c.last_connected_at.is_(None),
                        room_agents.c.last_connected_at < now - ROOM_USE_WRITE_EVERY,
                    ),
                )
            )
        ).scalars()
    )
    if not stale:
        return
    # What the agent gets before the write and after it, from one read of
    # which skills are on its rooms and none of their content: the ranking
    # moves only the rooms past a count (rooms with skills, or room skills).
    inputs = await load_room_skill_inputs(session, [agent_id], with_content=False)
    await session.execute(
        update(room_agents)
        .where(
            room_agents.c.tenant_id == tenant_id,
            room_agents.c.agent_id == agent_id,
            room_agents.c.room_id.in_(stale),
        )
        .values(last_connected_at=now)
    )
    if agent_id not in inputs.agents:
        return  # in no active room with skills: nothing to move
    before = inputs.resolve()[agent_id]
    after = inputs.resolve(used_now=dict.fromkeys(stale, now))[agent_id]
    if after.rooms != before.rooms:
        await skill_delivery.restart_agents_on_commit(session, tenant_id, [agent_id])


def status_shown_to(
    inputs: RoomSkillInputs,
    resolved: Mapping[str, RoomSkillsResolution],
    *,
    agent_id: str,
    room_id: str,
    skill_id: str,
    viewer_owns_agent: bool,
    viewer_can_read: Callable[[RoomSkill], bool],
) -> RoomSkillStatus | None:
    """The status a viewer is shown for whether `agent_id` gets `skill_id` in
    `room_id`. The agent's owner sees the real one. Anyone else never sees a
    status that depends on a skill they can't check: not `own_skill_same_name`
    (the agent's own skill may be a template's, or attached, and saying so
    says what the agent has), and not `room_skill_same_name` when the earlier
    skill of that name is one they can't read. They see what the agent would
    have without the blocking skill: sent (as its device takes it), or
    `over_count`."""
    status = (resolved.get(agent_id) or RoomSkillsResolution()).status.get(
        (room_id, skill_id)
    )
    agent = inputs.agents.get(agent_id)
    if viewer_owns_agent or agent is None or status is None:
        return status
    if status == "own_skill_same_name":
        named = next(
            (
                s
                for r in agent.rooms
                if r.room_id == room_id
                for s in r.skills
                if s.skill_id == skill_id
            ),
            None,
        )
        if named is None:
            return status
        unblocked = dataclasses.replace(
            agent,
            own_names=agent.own_names - {named.name},
            own_ids=agent.own_ids - {skill_id},
        )
    elif status == "room_skill_same_name":
        room = next((r for r in agent.rooms if r.room_id == room_id), None)
        this = (
            next((s for s in room.skills if s.skill_id == skill_id), None)
            if room
            else None
        )
        if room is None or this is None:
            return status
        earlier = [
            s
            for s in room.skills
            if s.name == this.name
            and s.skill_id != skill_id
            and (s.attached_at, s.skill_id) < (this.attached_at, this.skill_id)
        ]
        if not earlier or any(viewer_can_read(s) for s in earlier):
            return status
        hidden = {s.skill_id for s in earlier}
        unblocked = dataclasses.replace(
            agent,
            rooms=[
                dataclasses.replace(
                    r, skills=[s for s in r.skills if s.skill_id not in hidden]
                )
                if r.room_id == room_id
                else r
                for r in agent.rooms
            ],
        )
    else:
        return status
    again = RoomSkillInputs(
        sharing_on=inputs.sharing_on, agents={agent_id: unblocked}
    ).resolve()[agent_id]
    return again.status.get((room_id, skill_id), status)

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

from switch_core import piece_digests, skill_delivery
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
from switch_core.db.stores.user_store import UserStore
from switch_core.feature_flags import skills_enabled
from switch_core.room_read_only import require_postable
from switch_core.room_skills import (
    Delivery,
    RoomAttachments,
    RoomSkill,
    RoomSkillsResolution,
    resolve_room_skills,
)
from switch_core.skill_access import can_read_skill
from switch_core.skill_delivery import SkillPiece, skill_pieces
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
    report_skill_shared,
    report_skill_unshared,
    report_skill_updated,
)

SHARING_OFF_DETAIL = "Your workspace admin has turned off skill sharing."
KEPT_COPY_NOT_SHAREABLE_DETAIL = (
    "A kept copy can't be shared. Duplicate it to your Library and share the duplicate."
)
KEPT_COPY_READ_ONLY_DETAIL = (
    "A kept copy can't be changed. Duplicate it to your Library and change "
    "the duplicate."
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


class SkillSharingDisabledError(PermissionError):
    """Raised when sharing is attempted while workspace skill sharing is off."""

    def __init__(self, message: str = SHARING_OFF_DETAIL) -> None:
        super().__init__(message)


class SkillNotOwnedError(LookupError):
    """Raised when the skill does not exist or is not owned by the acting user."""

    def __init__(self, message: str = "Skill not found") -> None:
        super().__init__(message)


class KeptCopyNotEditableError(ValueError):
    """Raised when trying to share or unshare a kept copy of another user's skill."""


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
    # A frozen or archived room is read-only: its skills don't change either.
    require_postable(room)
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
    # A backstop for any way out of a room nothing else prunes: a private
    # skill whose owner has gone counts toward nothing before it can block
    # this attach.
    from switch_core.db.stores.room_store import RoomStore

    await RoomStore().drop_private_skills_of_absent_owners(session, [room_id])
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
        # Some may be private skills the caller can't see or remove: telling
        # them to remove one from a list that shows none helps nobody.
        hidden = any(
            not can_read_skill(a.skill, user_id, sharing_on=sharing_on) for a in on_room
        )
        raise SkillAttachLimitError(
            f"This room has {limit} skills, the most it can have, and some are "
            "private skills only their owners can remove."
            if hidden
            else f"This room has {limit} skills, the most it can have; remove one first."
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
    commits. Raises `RoomReadOnly` for a frozen or archived room, locked
    first so an archive can't slip in between."""
    room = (
        await session.execute(
            select(Room)
            .where(Room.tenant_id == require_tenant_id(), Room.id == room_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if room is None:
        return False
    require_postable(room)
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
    load: Callable[[str, str, RoomSkill], bool] | None = None,
) -> RoomSkillInputs:
    """Read what deciding `agent_ids`' room skills needs. Without content,
    no skill file is read: enough to say which skills each agent gets, not
    what is in them, nor whether the server can load them.

    With content, the files of the skills sent are read, and only those
    (`_with_sent_content`); `load` (agent id, room id, skill id) narrows
    that to the ones a caller needs (agent id, room id, skill)."""
    inputs = await _room_skill_inputs(session, agent_ids, store=store)
    if not with_content:
        return inputs
    return await _with_sent_content(session, inputs, store=store, load=load)


async def _with_sent_content(
    session: AsyncSession,
    inputs: RoomSkillInputs,
    *,
    store: SkillStore,
    load: Callable[[str, str, RoomSkill], bool] | None,
) -> RoomSkillInputs:
    """`inputs` with the content of each skill sent, read for those alone.

    The decision needs no files, so it is made first, and the sent skills'
    files read after. One that then can't be loaded is `skill_unavailable`,
    and the decision is made again without it, which may send another in its
    place, until every skill sent has loaded. A skill not sent keeps its
    stand-in, so one whose files are broken isn't known to be: it shows as
    not sent for the reason it would be anyway (over the count, say), and a
    room past the limit only because of it stays past it."""
    loaded: dict[tuple[str, str, str], Mapping[str, Any] | None] = {}
    while True:
        skills = {
            (agent_id, room.room_id, skill.skill_id): skill
            for agent_id, agent in inputs.agents.items()
            for room in agent.rooms
            for skill in room.skills
        }
        wanted = [
            (agent_id, room_id, skill_id)
            for agent_id, resolution in inputs.resolve().items()
            for room_id, skill_ids in resolution.rooms.items()
            for skill_id in skill_ids
            if (agent_id, room_id, skill_id) not in loaded
            and (
                load is None
                or load(agent_id, room_id, skills[(agent_id, room_id, skill_id)])
            )
        ]
        if not wanted:
            return inputs
        loaded.update(
            await store.room_wires(
                session,
                [(key, inputs.agents[key[0]].owner_id, key[2]) for key in wanted],
            )
        )
        inputs = dataclasses.replace(
            inputs,
            agents={
                agent_id: dataclasses.replace(
                    agent,
                    rooms=[
                        dataclasses.replace(
                            room,
                            skills=[
                                dataclasses.replace(
                                    skill,
                                    wire=loaded[
                                        (agent_id, room.room_id, skill.skill_id)
                                    ],
                                )
                                if (agent_id, room.room_id, skill.skill_id) in loaded
                                else skill
                                for skill in room.skills
                            ],
                        )
                        for room in agent.rooms
                    ],
                )
                for agent_id, agent in inputs.agents.items()
            },
        )


async def _room_skill_inputs(
    session: AsyncSession, agent_ids: Collection[str], *, store: SkillStore
) -> RoomSkillInputs:
    """`load_room_skill_inputs` without content: each skill the agent's owner
    may use stands in as `{"name"}`, its files unread."""
    tenant_id = require_tenant_id()
    sharing_on = await store.sharing_on(session)
    in_rooms = (
        await store.room_bundles_for_agents(
            session, agent_ids, sharing_on=sharing_on, with_content=False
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
    managed = await _managed_definitions(session, ids)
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
        delivery = _delivery_of(agent_id in managed, features)
        agents[agent_id] = _AgentRoomInputs(
            owner_id=owners.get(agent_id),
            own_names=own_names,
            own_ids=frozenset(sid for sid, slug in own_attached if slug in own_names),
            delivery=delivery,
            rooms=in_rooms[agent_id],
        )
    return RoomSkillInputs(sharing_on=sharing_on, agents=agents)


async def _managed_definitions(
    session: AsyncSession, agent_ids: Collection[str]
) -> dict[str, tuple[dict[str, Any] | None, list[str] | None]]:
    """Each managed agent's definition and its device's features, by agent id."""
    tenant_id = require_tenant_id()
    rows = await session.execute(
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
            AgentDefinition.agent_id.in_(list(agent_ids)),
        )
    )
    return {agent_id: (definition, features) for agent_id, definition, features in rows}


# No released controller sends `skills.rooms` yet, so no device can be
# updated to take room skills: telling a person to update one would send them
# looking for an update that doesn't exist. Until a device advertises it, a
# managed agent without it gets its rooms' skills as an unmanaged agent does,
# through the room index and `read_skill` (`index_only`), and nobody is told
# its device needs an update. Turned on when controllers send the feature.
DEVICE_UPDATE_HINTS = False


def _delivery_of(managed: bool, features: list[str] | None) -> Delivery:
    if not managed:
        return "unmanaged"
    # A device takes room skills on disk only by pieces, so it lists
    # `skills.rooms` only beside `skills.pieces`; both, to be sure.
    if ROOM_SKILLS_FEATURE in (features or []) and "skills.pieces" in (features or []):
        return "current"
    return "needs_update" if DEVICE_UPDATE_HINTS else "unmanaged"


async def agents_needing_device_update(
    session: AsyncSession, agent_ids: Collection[str]
) -> set[str]:
    """The agents among `agent_ids` on a device that doesn't take room skills
    yet: by the device alone, whatever rooms or skills they have."""
    if not agent_ids:
        return set()
    managed = await _managed_definitions(session, agent_ids)
    return {
        agent_id
        for agent_id, (_definition, features) in managed.items()
        if _delivery_of(True, features) == "needs_update"
    }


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
    the key out. A skill its owner may not use is never named. Reads no
    skill's content: one the server can't load is listed, and `read_skill`
    says so when asked for it."""
    if not skills_enabled(flags):
        return None
    inputs = await load_room_skill_inputs(session, [agent_id], with_content=False)
    resolution = inputs.resolve().get(agent_id)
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
    (`name`, `content`, `files`), or None. Reads the agent's room skills
    once, for what it gets and what is in them."""
    # Read only the one asked for: the agent's other room skills are
    # decided on without their files.
    inputs = await load_room_skill_inputs(
        session,
        [agent_id],
        load=lambda _agent, room, skill: room == room_id and skill.name == slug,
    )
    resolution = inputs.resolve().get(agent_id)
    agent = inputs.agents.get(agent_id)
    if resolution is None or agent is None:
        return None
    for room in agent.rooms:
        if room.room_id != room_id:
            continue
        for skill in room.skills:
            if (
                skill.name == slug
                and skill.wire is not None
                and "content" in skill.wire
                and resolution.status.get((room_id, skill.skill_id)) in _GETS
            ):
                return dict(skill.wire)
    return None


async def room_skill_sent(
    session: AsyncSession, agent_id: str, room_id: str, slug: str
) -> bool:
    """Whether the agent gets a skill named `slug` in the room, decided
    without reading any skill's files: so `read_skill` can say a room skill's
    files are missing from storage rather than that it isn't the agent's."""
    inputs = await load_room_skill_inputs(session, [agent_id], with_content=False)
    resolution = inputs.resolve().get(agent_id)
    agent = inputs.agents.get(agent_id)
    if resolution is None or agent is None:
        return False
    return any(
        skill.name == slug and resolution.status.get((room_id, skill.skill_id)) in _GETS
        for room in agent.rooms
        if room.room_id == room_id
        for skill in room.skills
    )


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


@dataclass(frozen=True)
class ShareSkillResult:
    """Outcome of `share_skill_for_user`."""

    bundle: SkillBundle
    changed: bool
    rejoined_count: int
    revisions: dict[str, int]


@dataclass(frozen=True)
class UnshareSkillResult:
    """Outcome of `unshare_skill_for_user`."""

    bundle: SkillBundle
    changed: bool
    kept_copy_count: int
    revisions: dict[str, int]


async def active_rooms_of(
    session: AsyncSession, store: SkillStore, skill_id: str
) -> list[Room]:
    """The active rooms `skill_id` is on, to tell them it changed."""
    room_ids = await store.room_ids_of_skill(session, skill_id)
    if not room_ids:
        return []
    return list(
        (
            await session.execute(
                select(Room).where(
                    Room.tenant_id == require_tenant_id(),
                    Room.id.in_(room_ids),
                    Room.archived_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )


async def share_skill_for_user(
    session: AsyncSession,
    *,
    user_id: str,
    skill_id: str,
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
) -> ShareSkillResult:
    """Share `skill_id` with the workspace for `user_id` under the full lock order.

    Locks the workspace sharing switch (`FOR SHARE`), then the Skill row
    (`FOR UPDATE`, checking ownership), loads the bundle, refuses kept copies,
    flips visibility to `"public"`, rejoins kept copies, bumps affected agent
    revisions, and schedules `skill_shared` after commit.

    The caller commits the session and calls `nudge_after_commit(result.revisions)`
    afterwards.
    """
    # Lock order: sharing setting FOR SHARE before the skill row FOR UPDATE; tests don't catch a swap.
    if not await store.sharing_on(session, lock=True):
        raise SkillSharingDisabledError()
    skill = await store.get(session, skill_id, for_update=True)
    if skill is None or skill.owner_id != user_id:
        raise SkillNotOwnedError()
    bundle = await store.load_bundle(session, skill)
    if bundle.skill.is_kept_copy:
        raise KeptCopyNotEditableError(KEPT_COPY_NOT_SHAREABLE_DETAIL)
    if bundle.skill.read_visibility == "public":
        return ShareSkillResult(
            bundle=bundle, changed=False, rejoined_count=0, revisions={}
        )
    await store.set_read_visibility(session, bundle.skill, "public")
    # Agents still holding a copy kept when it stopped being shared are back on
    # it, with whatever changed while it was private.
    rejoined = await store.rejoin_kept_copies(session, bundle.skill)
    # And other people's agents in the rooms it is on now get it.
    revisions = await notify_agent_skills_changed(
        session,
        sorted(
            set(rejoined)
            | set(await store.agents_in_rooms_with(session, [bundle.skill.id]))
        ),
    )
    report_skill_shared(
        session,
        telemetry,
        rejoined_agent_count=len(rejoined),
    )
    return ShareSkillResult(
        bundle=bundle,
        changed=True,
        rejoined_count=len(rejoined),
        revisions=revisions,
    )


async def unshare_skill_for_user(
    session: AsyncSession,
    *,
    user_id: str,
    skill_id: str,
    telemetry: TelemetryService | None,
    store: SkillStore = _SKILL_STORE,
) -> UnshareSkillResult:
    """Make `skill_id` private again for `user_id`.

    Allowed even while workspace skill sharing is turned off. Other members'
    agents using the skill receive frozen kept copies, affected controllers are
    marked for revision bump, and `skill_unshared` is scheduled after commit.

    The caller commits the session and calls `nudge_after_commit(result.revisions)`
    afterwards.
    """
    skill = await store.get(session, skill_id, for_update=True)
    if skill is None or skill.owner_id != user_id:
        raise SkillNotOwnedError()
    bundle = await store.load_bundle(session, skill)
    if bundle.skill.is_kept_copy:
        raise KeptCopyNotEditableError(KEPT_COPY_READ_ONLY_DETAIL)
    if bundle.skill.read_visibility != "public":
        return UnshareSkillResult(
            bundle=bundle, changed=False, kept_copy_count=0, revisions={}
        )
    # The rooms it was named in, while sharing is on, are told it now
    # reaches only its owner's agents there.
    named = await store.sharing_on(session)
    told = await active_rooms_of(session, store, bundle.skill.id) if named else []
    kept = await store.keep_copies_for_others(session, bundle.skill, "unshared")
    await store.set_read_visibility(session, bundle.skill, "private")
    # A room its owner no longer takes part in loses it outright, and is told
    # so by the name it saw it added under, rather than keeping a skill nobody
    # gets. Only this skill: the rooms it stays on are told it went private,
    # whatever else is in them.
    from switch_core.db.stores.room_store import RoomStore
    from switch_core.room_skill_notices import (
        skill_made_private_notice,
        tell_rooms_on_commit,
    )

    dropped = await RoomStore().drop_private_skills_of_absent_owners(
        session,
        await store.room_ids_of_skill(session, bundle.skill.id),
        only_skill_id=bundle.skill.id,
        name=(bundle.skill.title or bundle.skill.slug) if named else None,
    )
    told = [room for room in told if room.id not in dropped]
    if told:
        owner = (await UserStore().names_by_id(session, {user_id})).get(user_id)
        tell_rooms_on_commit(
            session,
            told,
            skill_made_private_notice(actor=owner or "its owner", skill=bundle.skill),
        )
    # Attached agents, nobody unless a copy had to take another short name;
    # but other people's agents in the rooms it is on lose it.
    revisions = await notify_agent_skills_changed(
        session,
        sorted(
            set(kept.restart_agent_ids)
            | set(await store.agents_in_rooms_with(session, [bundle.skill.id]))
        ),
    )
    report_skill_unshared(
        session,
        telemetry,
        kept_copy_count=len(kept.copies),
    )
    return UnshareSkillResult(
        bundle=bundle,
        changed=True,
        kept_copy_count=len(kept.copies),
        revisions=revisions,
    )


async def room_skill_pieces_for(
    session: AsyncSession,
    agent_ids: Collection[str],
    *,
    store: SkillStore = _SKILL_STORE,
) -> dict[str, dict[str, list[SkillPiece]]]:
    """The room skills each of `agent_ids` gets on its device, as pieces by
    room id, for its skill index's `rooms` map: only an agent whose device
    takes them (`current`), and only what the resolver sends it, which is
    what `room_skill_index` lists (an own skill of the name wins, past the
    counts is left out). Each piece's digest is noted in `piece_digests`, so
    a download of one reads only that skill (`room_skill_piece`)."""
    inputs = await load_room_skill_inputs(session, agent_ids, store=store)
    resolved = inputs.resolve()
    by_agent: dict[str, dict[str, list[SkillPiece]]] = {}
    built: dict[tuple[str, str], SkillPiece] = {}
    for agent_id, agent in inputs.agents.items():
        resolution = resolved.get(agent_id)
        if resolution is None or agent.delivery != "current":
            continue
        wires = {
            (room.room_id, skill.skill_id): skill.wire
            for room in agent.rooms
            for skill in room.skills
            if skill.wire is not None
        }
        rooms: dict[str, list[SkillPiece]] = {}
        for room_id, skill_ids in resolution.rooms.items():
            pieces: list[SkillPiece] = []
            for skill_id in skill_ids:
                wire = wires.get((room_id, skill_id))
                if wire is None:
                    continue
                for piece in skill_pieces([dict(wire)]):
                    pieces.append(piece)
                    built[(agent_id, skill_id)] = piece
            if pieces:
                rooms[room_id] = pieces
        if rooms:
            by_agent[agent_id] = rooms
    if built:
        keys = await store.piece_digest_keys(
            session,
            [
                ((agent_id, skill_id), inputs.agents[agent_id].owner_id, skill_id)
                for agent_id, skill_id in built
            ],
        )
        cache = piece_digests.cache()
        for at, digest_key in keys.items():
            cache.put(digest_key, built[at].digest)
    return by_agent


async def room_skill_piece(
    session: AsyncSession,
    agent_id: str,
    digest: str,
    *,
    store: SkillStore = _SKILL_STORE,
) -> SkillPiece | None:
    """The room skill `agent_id` is sent whose piece is `digest`, reading
    only that skill's files, or None when this process can't tell which it
    is without reading them all (`room_skill_pieces_for` does that).

    Which skills the agent is sent is worked out from metadata, as for the
    assignment; `piece_digests` is asked only about those, so it can't hand
    over a skill the agent isn't sent. A skill sent only because another
    won't load isn't among them, and is found the long way. The piece built
    is checked against `digest`, so a stale entry is a miss."""
    inputs = await load_room_skill_inputs(
        session, [agent_id], store=store, with_content=False
    )
    agent = inputs.agents.get(agent_id)
    resolution = inputs.resolve().get(agent_id)
    if agent is None or resolution is None or agent.delivery != "current":
        return None
    sent = list(
        dict.fromkeys(
            skill_id
            for skill_ids in resolution.rooms.values()
            for skill_id in skill_ids
        )
    )
    keys = await store.piece_digest_keys(
        session, [(skill_id, agent.owner_id, skill_id) for skill_id in sent]
    )
    cache = piece_digests.cache()
    skill_id = next(
        (at for at, digest_key in keys.items() if cache.get(digest_key) == digest),
        None,
    )
    if skill_id is None:
        return None
    wire = (
        await store.room_wires(session, [(skill_id, agent.owner_id, skill_id)])
    ).get(skill_id)
    if wire is None:
        return None
    return next(
        (piece for piece in skill_pieces([dict(wire)]) if piece.digest == digest),
        None,
    )

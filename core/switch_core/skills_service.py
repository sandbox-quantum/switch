"""Shared Library skill attachment rules and controller change notifications.

The notifications go through `skill_delivery`, which holds the one registered
notifier; this module keeps the signatures the agent tools and routes use.

Used by gateway routes and agent MCP skill tools so every path enforces the
same built-in name clash check, per-agent skill cap, revision bump, and
controller nudge behaviour.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import skill_delivery
from switch_core.db.models import Agent, Skill, require_tenant_id
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.skill_store import (
    KeptCopyNotAttachable,
    SkillBundle,
    SkillStore,
    built_in_skill_names,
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
)
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.skills import (
    report_skill_attached,
    report_skill_created,
    report_skill_detached,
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
    revisions = await notify_agent_skills_changed(session, rejoined)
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
    kept = await store.keep_copies_for_others(session, bundle.skill, "unshared")
    await store.set_read_visibility(session, bundle.skill, "private")
    # Nobody, unless a copy had to take another short name.
    revisions = await notify_agent_skills_changed(session, kept.restart_agent_ids)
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

"""Agent MCP skill tools: `read_skill`, `list_skills`, `save_skill`, `attach_skill`, `detach_skill`."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_exposure import others_can_address
from switch_core.bridges.agent.agent_change_requests import hold_skill_attach
from switch_core.bridges.agent.operations.agent_management import acting_owner_id
from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import operation
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import Agent, AgentDefinition, Skill, User, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SKILL_MAIN_PATH, SkillStore
from switch_core.feature_flags import skills_enabled
from switch_core.skill_validation import (
    extract_frontmatter_description,
    log_unrenderable_skill_once,
    merge_assignment_skills,
    normalize_skill_file_path,
    render_skill_markdown,
    render_skill_markdown_cached,
    validate_skill_content,
    validate_skill_description,
    validate_skill_files,
    validate_skill_name,
    validate_skill_title,
    validate_skill_total_bytes,
)
from switch_core.skills_service import (
    attach_skill_to_agent_checked,
    check_attach_skill_to_agent,
    notify_agent_skills_changed,
    nudge_after_commit,
)

_SKILL_STORE = SkillStore()
_AGENT_STORE = AgentStore()
_DEFINITION_STORE = AgentDefinitionStore()
_logger = logging.getLogger(__name__)


def _require_skills_enabled(protocol: Any) -> None:
    if not skills_enabled(protocol.config.feature_flags):
        raise ValueError("Skills are not enabled on this Switch server.")


def _is_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate == "23505":
        return True
    return "unique" in str(orig).lower()


async def _load_caller_agent(session: AsyncSession, agent_id: str) -> Agent:
    agent = await _AGENT_STORE.get(session, agent_id)
    if agent is None:
        raise ValueError(f"Unknown agent: {agent_id}")
    return agent


async def _require_acting_owner(
    session: AsyncSession, agent: Agent, action: str
) -> str:
    """Resolve who `agent` acts for via `acting_owner_id`, refusing shared-token
    or ownerless agents."""
    owner_id = await acting_owner_id(session, agent)
    if owner_id is None:
        raise ValueError(
            f"Agent {agent.name!r} has no owner, so it cannot {action} skills."
        )
    return owner_id


async def _resolve_target_agent(
    session: AsyncSession,
    caller: Agent,
    owner_id: str,
    target_agent_name: str | None,
) -> Agent:
    """Resolve the target agent for attach/detach; targeting another agent needs can_manage_agents."""
    if (
        target_agent_name is None
        or not target_agent_name.strip()
        or target_agent_name.strip() in {caller.name, caller.id}
    ):
        return caller
    wanted = target_agent_name.strip()
    if not caller.can_manage_agents:
        raise ValueError(
            f"Agent {caller.name!r} cannot change skills on another agent ({wanted!r}) "
            "because 'Can manage agents' is not enabled for it."
        )
    tenant_id = require_tenant_id()
    matches = list(
        (
            await session.execute(
                select(Agent).where(
                    Agent.tenant_id == tenant_id,
                    (Agent.name == wanted) | (Agent.id == wanted),
                )
            )
        )
        .scalars()
        .all()
    )
    owned_matches = [m for m in matches if m.owner_id == owner_id]
    if len(owned_matches) > 1:
        raise ValueError(
            f"Ambiguous agent reference {wanted!r}: matches both an agent name and an agent ID."
        )
    if not owned_matches:
        raise ValueError(f"Managed agent {wanted!r} not found for your owner.")
    return owned_matches[0]


async def _bump_and_nudge(
    session: AsyncSession, agent_ids: list[str]
) -> dict[str, int]:
    if not agent_ids:
        return {}
    return await notify_agent_skills_changed(session, agent_ids)


@operation
async def read_skill(name: str, path: str | None = None) -> dict[str, Any]:
    """Read a Switch skill attached to this agent (SKILL.md or a companion file).

    Call with `name` alone to read the skill's `SKILL.md` and see the list of
    any companion files in that skill bundle. Pass `path` (e.g.
    `references/guide.md`) to read a specific companion file.

    Args:
        name: The skill's short name (slug), e.g. `release-checklist`.
        path: Optional relative file path inside the skill folder. Defaults to
            `SKILL.md`.

    Returns:
        `{name, path, content}` plus `files` (list of companion file paths) when
        reading `SKILL.md`.

    """
    slug = validate_skill_name(name)
    target_path = (
        SKILL_MAIN_PATH
        if path is None or not path.strip()
        else normalize_skill_file_path(
            path.strip(), allow_main=True, enforce_allowlist=False
        )
    )
    agent_id = get_agent_id()
    protocol = get_protocol()

    async with tenant_session(protocol.session_factory, require_tenant_id()) as session:
        def_row = (
            await session.execute(
                select(AgentDefinition).where(
                    AgentDefinition.tenant_id == require_tenant_id(),
                    AgentDefinition.agent_id == agent_id,
                )
            )
        ).scalar_one_or_none()
        base_skills = (
            [s for s in (def_row.definition.get("skills") or []) if isinstance(s, dict)]
            if def_row is not None and isinstance(def_row.definition, dict)
            else []
        )
        # Library skills only when the deployment has skills on; a template's
        # own skills (switch-buddy's) are read either way.
        bundles = (
            (await _SKILL_STORE.list_bundles_for_agents(session, [agent_id])).get(
                agent_id, []
            )
            if skills_enabled(protocol.config.feature_flags)
            else []
        )
        wire_attached: list[dict[str, Any]] = []
        for b in bundles:
            try:
                rendered = render_skill_markdown_cached(
                    b.skill.slug, b.skill.description, b.content
                )
            except Exception as exc:
                log_unrenderable_skill_once(
                    "read_skill",
                    b.skill.id,
                    b.skill.slug,
                    b.skill.updated_at,
                    exc,
                )
                continue
            wire_attached.append(
                {
                    "name": b.skill.slug,
                    "content": rendered,
                    **({"files": dict(b.files)} if b.files else {}),
                }
            )
        merged = merge_assignment_skills(base_skills, wire_attached)
        for entry in merged:
            if not isinstance(entry, dict) or entry.get("name") != slug:
                continue
            raw_files = entry.get("files")
            extra_files = (
                {
                    str(k): str(v)
                    for k, v in raw_files.items()
                    if isinstance(k, str) and isinstance(v, str)
                }
                if isinstance(raw_files, dict)
                else {}
            )
            if target_path == SKILL_MAIN_PATH:
                return {
                    "name": slug,
                    "path": SKILL_MAIN_PATH,
                    "content": str(entry.get("content") or ""),
                    "files": sorted(extra_files.keys()),
                }
            if target_path not in extra_files:
                raise ValueError(f"File {target_path!r} not found in skill {slug!r}")
            return {
                "name": slug,
                "path": target_path,
                "content": extra_files[target_path],
            }

    raise ValueError(f"Skill {slug!r} is not attached to this agent")


@operation
async def list_skills() -> dict[str, Any]:
    """List skills attached to this agent and, when private to your owner, your owner's Library.

    Always returns `attached`: every skill currently attached to this agent
    (both built-in skills and Library skills), with each skill's short `name`,
    `description`, `source` (`"built_in"` or `"library"`), and companion `files`.

    When only your owner (and your owner's own agents) can address you, this
    also returns `library`: every skill in your owner's Switch Library so you
    can see what already exists before calling `save_skill` or `attach_skill`.
    When other people can address you (or the agent has no owner), `library` is
    empty and `library_visible` is `false`.

    Returns:
        `{attached: [...], library: [...], library_visible: bool}`.

    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    _require_skills_enabled(protocol)
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        agent = await _load_caller_agent(session, agent_id)
        def_row = (
            await session.execute(
                select(AgentDefinition).where(
                    AgentDefinition.tenant_id == tenant_id,
                    AgentDefinition.agent_id == agent_id,
                )
            )
        ).scalar_one_or_none()
        base_skills = (
            [s for s in (def_row.definition.get("skills") or []) if isinstance(s, dict)]
            if def_row is not None and isinstance(def_row.definition, dict)
            else []
        )
        bundles = (await _SKILL_STORE.list_bundles_for_agents(session, [agent_id])).get(
            agent_id, []
        )

        attached: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for entry in base_skills:
            sname = str(entry.get("name") or "")
            if not sname or sname in seen_names:
                continue
            seen_names.add(sname)
            raw_files = entry.get("files")
            fpaths = (
                sorted(str(k) for k in raw_files.keys())
                if isinstance(raw_files, dict)
                else []
            )
            attached.append(
                {
                    "name": sname,
                    "title": sname,
                    "description": extract_frontmatter_description(
                        str(entry.get("content") or "")
                    ),
                    "source": "built_in",
                    "files": fpaths,
                }
            )

        attached_library_ids: set[str] = set()
        for b in bundles:
            attached_library_ids.add(b.skill.id)
            if b.skill.slug in seen_names:
                continue
            seen_names.add(b.skill.slug)
            attached.append(
                {
                    "id": b.skill.id,
                    "name": b.skill.slug,
                    "title": b.skill.title,
                    "description": b.skill.description,
                    "source": "library",
                    "files": sorted(b.files.keys()),
                }
            )

        owner_id = await acting_owner_id(session, agent)
        library_visible = owner_id is not None and not await others_can_address(
            session, agent
        )
        library: list[dict[str, Any]] = []
        if library_visible and owner_id is not None:
            owner_skills = await _SKILL_STORE.list_for_user(session, owner_id)
            file_counts = await _SKILL_STORE.file_counts(
                session, [s.id for s in owner_skills]
            )
            for s in owner_skills:
                library.append(
                    {
                        "id": s.id,
                        "name": s.slug,
                        "title": s.title,
                        "description": s.description,
                        "attached": s.id in attached_library_ids,
                        "file_count": file_counts.get(s.id, 1),
                    }
                )

        return {
            "attached": attached,
            "library": library,
            "library_visible": library_visible,
        }


@operation
async def save_skill(
    name: str,
    content: str,
    title: str | None = None,
    description: str | None = None,
    files: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create or update a skill in your owner's Switch Library.

    Never deletes skills. Every save runs through allowlist, path, frontmatter,
    and size validation using the server's configured skill limits.

    Use `name` as a lowercase slug (`a-z`, `0-9`, `-`, `_`, max 64 chars, e.g.
    `release-checklist`). `content` is the `SKILL.md` markdown body; Switch
    syncs `name` and `description` in YAML frontmatter automatically. Optionally
    pass `files` as `{relative_path: text_content}` for text and runnable script
    companion files (`.md`, `.txt`, `.json`, `.yaml`, `.sh`, `.py`, `.js`,
    `.ps1`, etc.; binary files and images are not allowed).

    Saving a skill does not attach it automatically — call `attach_skill`
    afterwards if you or another managed agent should use it. Updating a skill
    that is already attached takes effect immediately on the agent's next
    message.

    Args:
        name: Lowercase skill short name (slug), e.g. `release-checklist`.
        content: Markdown body of `SKILL.md` (with or without YAML frontmatter).
        title: Optional human-readable display title. Defaults to `name`.
        description: Optional short description of when an agent should use
            this skill (max 1,024 chars). Falls back to frontmatter if omitted.
        files: Optional mapping of relative companion file paths to UTF-8 text.

    Returns:
        `{id, name, title, description, file_count, created}`.

    """
    slug = validate_skill_name(name)
    validated_title = validate_skill_title(title)
    agent_id = get_agent_id()
    protocol = get_protocol()
    _require_skills_enabled(protocol)
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        agent = await _load_caller_agent(session, agent_id)
        owner_id = await _require_acting_owner(session, agent, "save")
        agent_name = agent.display_name or agent.name

        existing = await _SKILL_STORE.get_by_owner_slug(session, owner_id, slug)
        existing_attached_ids: list[str] = []
        if existing is not None:
            attached_now = await _SKILL_STORE.list_skill_agents(session, existing.id)
            existing_attached_ids = [a.id for a in attached_now]
            other_agents = [a for a in attached_now if a.id != agent_id]
            if other_agents and not agent.can_manage_agents:
                raise ValueError(
                    f"Skill {slug!r} is attached to another agent; "
                    f"agent {agent.name!r} needs 'Can manage agents' to overwrite it."
                )
        existing_bundle = (
            await _SKILL_STORE.get_bundle(session, existing.id)
            if existing is not None
            else None
        )
        existing_id = existing.id if existing is not None else None
        existing_title = existing.title if existing is not None else None
        existing_desc = existing.description if existing is not None else ""
        existing_files = (
            dict(existing_bundle.files) if existing_bundle is not None else {}
        )

        raw_desc = (
            description
            if description is not None
            else (extract_frontmatter_description(content) or existing_desc)
        )
        effective_desc = validate_skill_description(raw_desc)
        canonical_content = await asyncio.to_thread(
            render_skill_markdown,
            slug,
            effective_desc,
            content,
            fallback_to_frontmatter=not bool(effective_desc),
        )
        validate_skill_content(canonical_content)

        if files is not None:
            effective_files = (
                validate_skill_files(
                    files,
                    enforce_allowlist=True,
                    allowed_existing_paths=set(existing_files.keys())
                    if existing_id is not None
                    else None,
                    unchanged_existing_files=existing_files
                    if existing_id is not None
                    else None,
                )
                or {}
            )
        else:
            effective_files = existing_files
        validate_skill_total_bytes(canonical_content, effective_files)

        effective_title = (
            validated_title
            if validated_title is not None
            else (slug if title is not None else (existing_title or slug))
        )

        affected_agent_ids: list[str] = list(existing_attached_ids)
        revisions: dict[str, int] = {}
        if existing_id is not None:
            saved = await _SKILL_STORE.update_fields(
                session,
                existing_id,
                title=effective_title,
                description=effective_desc,
                content=canonical_content,
                files=effective_files if files is not None else None,
            )
            attached_agents = await _SKILL_STORE.list_skill_agents(
                session, saved.skill.id
            )
            affected_agent_ids = [a.id for a in attached_agents]
            revisions = await _bump_and_nudge(session, affected_agent_ids)
            created_new = False
        else:
            skill_row = Skill(
                tenant_id=tenant_id,
                slug=slug,
                title=effective_title,
                description=effective_desc,
                owner_id=owner_id,
                source_kind="agent",
            )
            try:
                saved = await _SKILL_STORE.create_with_files(
                    session,
                    skill_row,
                    content=canonical_content,
                    files=effective_files,
                )
            except IntegrityError as exc:
                if _is_unique_violation(exc):
                    raise ValueError(
                        f"Skill {slug!r} was created concurrently; try again."
                    ) from exc
                raise
            created_new = True

        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=None,
            action=AuditAction.SKILL_SAVED_BY_AGENT,
            target_type="skill",
            target_id=saved.skill.id,
            details={
                "agent_id": agent_id,
                "agent_name": agent_name,
                "slug": slug,
                "created": created_new,
                "file_count": saved.file_count,
                "affected_agent_ids": affected_agent_ids,
            },
        )
        await session.commit()
        if revisions:
            nudge_after_commit(revisions)

        return {
            "id": saved.skill.id,
            "name": saved.skill.slug,
            "title": saved.skill.title,
            "description": saved.skill.description,
            "file_count": saved.file_count,
            "created": created_new,
        }


@operation
async def attach_skill(name: str, agent_name: str | None = None) -> dict[str, Any]:
    """Attach a skill from your owner's Library to yourself or another managed agent.

    When only your owner (and your owner's own agents) can address both you and
    the target agent, the skill attaches immediately. When anyone other than
    your owner can address either you or the target agent, Switch posts an
    approval notice in the connected room and waits for your owner to press
    Approve or send `!agent-change <agent_name> confirm` within ten minutes.

    To attach a skill to another of your owner's agents, this agent must have
    'Can manage agents' enabled. Changes reach the agent from its next message.

    Args:
        name: Short name (slug) of a skill in your owner's Library.
        agent_name: Optional name or ID of another agent owned by your owner.
            Omit to attach the skill to yourself.

    Returns:
        `{skill_id, name, agent_id, agent_name, attached: true}` when applied
        immediately, or `{status: "awaiting_confirmation", ...}` when waiting
        for your owner's approval in the room.

    """
    slug = validate_skill_name(name)
    caller_id = get_agent_id()
    protocol = get_protocol()
    _require_skills_enabled(protocol)
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        caller = await _load_caller_agent(session, caller_id)
        owner_id = await _require_acting_owner(session, caller, "attach")
        target = await _resolve_target_agent(session, caller, owner_id, agent_name)

        skill = await _SKILL_STORE.get_by_owner_slug(session, owner_id, slug)
        if skill is None:
            raise ValueError(f"Skill {slug!r} not found in your owner's Library.")

        would_add = await check_attach_skill_to_agent(
            session,
            target.id,
            skill,
            store=_SKILL_STORE,
            definition_store=_DEFINITION_STORE,
        )
        if not would_add:
            return {
                "skill_id": skill.id,
                "name": skill.slug,
                "agent_id": target.id,
                "agent_name": target.name,
                "attached": True,
                "already_attached": True,
            }

        needs_approval = await others_can_address(session, caller) or (
            target.id != caller.id and await others_can_address(session, target)
        )
        if not needs_approval:
            added = await attach_skill_to_agent_checked(
                session,
                target.id,
                skill,
                store=_SKILL_STORE,
                definition_store=_DEFINITION_STORE,
            )
            if added:
                revisions = await _bump_and_nudge(session, [target.id])
                await record_audit_event(
                    session,
                    tenant_id=tenant_id,
                    actor_user_id=None,
                    action=AuditAction.SKILL_ATTACHED_BY_AGENT,
                    target_type="skill",
                    target_id=skill.id,
                    details={
                        "actor_agent_id": caller.id,
                        "actor_agent_name": caller.display_name or caller.name,
                        "target_agent_id": target.id,
                        "target_agent_name": target.name,
                        "slug": slug,
                        "approved_by_owner": False,
                    },
                )
                await session.commit()
                if revisions:
                    nudge_after_commit(revisions)

            return {
                "skill_id": skill.id,
                "name": skill.slug,
                "agent_id": target.id,
                "agent_name": target.name,
                "attached": True,
            }

        owner = await session.get(User, owner_id)
        if owner is None:
            raise ValueError(
                f"Agent {caller.name!r}'s owner no longer exists, so it cannot attach skills."
            )
        target_id = target.id
        target_name = target.name
        skill_id = skill.id
        skill_slug = skill.slug
        skill_title = skill.title
        skill_description = skill.description
        caller_display = caller.display_name or caller.name

    async def apply() -> None:
        revisions: dict[str, int] = {}
        async with tenant_session(protocol.session_factory, tenant_id) as session:
            row = await session.get(Agent, target_id)
            if row is None or row.owner_id != owner_id:
                raise ValueError(f"Agent not found: {target_id}")
            current_skill = await _SKILL_STORE.get(session, skill_id)
            if current_skill is None or current_skill.owner_id != owner_id:
                raise ValueError(
                    f"Skill {skill_slug!r} no longer exists in your Library."
                )
            added = await attach_skill_to_agent_checked(
                session,
                row.id,
                current_skill,
                store=_SKILL_STORE,
                definition_store=_DEFINITION_STORE,
            )
            if added:
                revisions = await _bump_and_nudge(session, [row.id])
                await record_audit_event(
                    session,
                    tenant_id=tenant_id,
                    actor_user_id=owner_id,
                    action=AuditAction.SKILL_ATTACHED_BY_AGENT,
                    target_type="skill",
                    target_id=current_skill.id,
                    details={
                        "actor_agent_id": caller_id,
                        "actor_agent_name": caller_display,
                        "target_agent_id": row.id,
                        "target_agent_name": target_name,
                        "slug": current_skill.slug,
                        "approved_by_owner": True,
                    },
                )
                await session.commit()
        if revisions:
            nudge_after_commit(revisions, tenant_id=tenant_id)

    held = await hold_skill_attach(
        protocol,
        room_id=await require_connected_room(),
        caller_id=caller_id,
        owner=owner,
        agent=target,
        skill_id=skill_id,
        skill_slug=skill_slug,
        skill_title=skill_title,
        skill_description=skill_description,
        apply=apply,
    )
    return {**held, "skill_id": skill_id, "skill_name": skill_slug}


@operation
async def detach_skill(name: str, agent_name: str | None = None) -> dict[str, Any]:
    """Detach a Library skill from yourself or another managed agent.

    The skill stays in your owner's Library. Detaching from another agent
    requires 'Can manage agents'. Changes reach the agent from its next
    message.

    Args:
        name: Short name (slug) of the skill to detach.
        agent_name: Optional name or ID of another agent owned by your owner.
            Omit to detach from yourself.

    Returns:
        `{skill_id, name, agent_id, agent_name, attached: false}`.

    """
    slug = validate_skill_name(name)
    caller_id = get_agent_id()
    protocol = get_protocol()
    _require_skills_enabled(protocol)
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        caller = await _load_caller_agent(session, caller_id)
        owner_id = await _require_acting_owner(session, caller, "detach")
        target = await _resolve_target_agent(session, caller, owner_id, agent_name)

        skill = await _SKILL_STORE.get_by_owner_slug(session, owner_id, slug)
        if skill is None:
            raise ValueError(f"Skill {slug!r} not found in your owner's Library.")

        removed = await _SKILL_STORE.detach_from_agent(session, target.id, skill.id)
        if removed:
            revisions = await _bump_and_nudge(session, [target.id])
            await record_audit_event(
                session,
                tenant_id=tenant_id,
                actor_user_id=None,
                action=AuditAction.SKILL_DETACHED_BY_AGENT,
                target_type="skill",
                target_id=skill.id,
                details={
                    "actor_agent_id": caller.id,
                    "actor_agent_name": caller.display_name or caller.name,
                    "target_agent_id": target.id,
                    "target_agent_name": target.name,
                    "slug": slug,
                },
            )
            await session.commit()
            if revisions:
                nudge_after_commit(revisions)

        return {
            "skill_id": skill.id,
            "name": skill.slug,
            "agent_id": target.id,
            "agent_name": target.name,
            "attached": False,
        }

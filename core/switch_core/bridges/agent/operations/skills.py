"""Agent MCP operations for reading, listing, saving, attaching, and detaching Switch skills."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_exposure import others_can_address
from switch_core.bridges.agent.operations.context import get_agent_id, get_protocol
from switch_core.bridges.agent.operations.registry import operation
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import Agent, AgentDefinition, Skill, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_store import SKILL_MAIN_PATH, SkillStore
from switch_core.gateway.skills import (
    _is_duplicate_slug_error,
    notify_agent_skills_changed,
    nudge_after_commit,
)
from switch_core.skill_validation import (
    MAX_SKILLS,
    extract_frontmatter_description,
    merge_assignment_skills,
    normalize_skill_file_path,
    render_skill_markdown,
    skill_bundle_sha256,
    skill_trust_content_sha256,
    validate_skill_content,
    validate_skill_description,
    validate_skill_files,
    validate_skill_files_for_update,
    validate_skill_name,
    validate_skill_total_bytes,
)
from switch_core.telemetry.skills import record_skill_load
from switch_core.trust.client import NullTrustClient
from switch_core.trust.skills import SkillTrustVerdict, check_skill_trust

_SKILL_STORE = SkillStore()
logger = logging.getLogger(__name__)


async def _load_caller_agent(session: AsyncSession, agent_id: str) -> Agent:
    tenant_id = require_tenant_id()
    agent = (
        await session.execute(
            select(Agent).where(Agent.tenant_id == tenant_id, Agent.id == agent_id)
        )
    ).scalar_one_or_none()
    if agent is None:
        raise ValueError("Calling agent not found")
    return agent


async def _require_private_library_access(session: AsyncSession, agent: Agent) -> str:
    """Return the acting owner id iff the agent has an acting owner and nobody
    outside the owner and their own agents can address it."""
    owner_id = await acting_owner_id(session, agent)
    if not owner_id:
        raise ValueError(
            "This agent has no owner, so it cannot access or modify a personal skill Library."
        )
    if await others_can_address(session, agent):
        raise ValueError(
            "Refused: your addressing policy allows others to address you (or uses a "
            "custom rule that names specific agents), so you cannot create, edit, "
            "attach, or detach Library skills. Ask your owner to make the change or "
            "narrow your addressing policy to only your owner and your owner's agents."
        )
    return owner_id


async def _resolve_target_agent(
    session: AsyncSession, caller: Agent, owner_id: str, agent_name: str | None
) -> Agent:
    if agent_name is None or not agent_name.strip():
        return caller
    wanted = agent_name.strip()
    if wanted == caller.name or wanted == caller.id:
        return caller
    if not caller.can_manage_agents:
        raise ValueError(
            "Refused: you need 'can manage agents' permission to change skills on another agent."
        )
    tenant_id = require_tenant_id()
    target = (
        await session.execute(
            select(Agent).where(Agent.tenant_id == tenant_id, Agent.name == wanted)
        )
    ).scalar_one_or_none()
    target_owner_id = (
        await acting_owner_id(session, target) if target is not None else None
    )
    if target is None or target_owner_id != owner_id:
        raise ValueError(f"Agent {wanted!r} not found among your owner's agents.")
    return target


async def _built_in_skill_names(session: AsyncSession, agent_id: str) -> set[str]:
    tenant_id = require_tenant_id()
    def_row = (
        await session.execute(
            select(AgentDefinition).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
            )
        )
    ).scalar_one_or_none()
    if def_row is None or not isinstance(def_row.definition, dict):
        return set()
    return {
        str(s.get("name") or "")
        for s in (def_row.definition.get("skills") or [])
        if isinstance(s, dict) and s.get("name")
    }


async def _attach_checked(
    session: AsyncSession,
    *,
    caller: Agent,
    target: Agent,
    skill: Skill,
    nothing_saved: bool = False,
) -> bool:
    """Validate built-in clash + MAX_SKILLS and attach `skill` to `target`."""
    suffix = " Nothing was saved." if nothing_saved else ""
    existing = await _SKILL_STORE.list_agent_skills(session, target.id)
    already = any(s.id == skill.id for s in existing)
    if not already:
        system_names = await _built_in_skill_names(session, target.id)
        if skill.slug in system_names:
            raise ValueError(
                f"Agent {target.name!r} already has a built-in skill named {skill.slug!r}.{suffix}"
            )
        combined = system_names | {s.slug for s in existing} | {skill.slug}
        if len(combined) > MAX_SKILLS:
            raise ValueError(
                f"An agent can have at most {MAX_SKILLS} skills total (including built-in template skills).{suffix}"
            )
    added = await _SKILL_STORE.attach_to_agent(session, target.id, skill.id)
    await record_audit_event(
        session,
        tenant_id=require_tenant_id(),
        actor_user_id=None,
        action=AuditAction.SKILL_ATTACHED_BY_AGENT,
        target_type="skill",
        target_id=skill.id,
        details={
            "slug": skill.slug,
            "agent_id": caller.id,
            "agent_name": caller.name,
            "target_agent_id": target.id,
            "target_agent_name": target.name,
            "already_attached": not added,
        },
    )
    return added


@operation
async def list_skills() -> dict[str, Any]:
    """List skills attached to this agent, and (when private) your owner's Library skills.

    Use this before calling `read_skill`, `save_skill`, `attach_skill`, or
    `detach_skill` to see what is already attached to you and what exists in
    your owner's Library.

    Access rule:
    - `attached` always lists the skills currently attached to this agent
      (both built-in template skills and attached Library skills).
    - `library` lists your owner's personal Library skills **only** when nobody
      outside your owner and your owner's own agents can address you. When
      others can address you, `library` is returned empty and
      `library_accessible` is `false`.

    Returns:
        `{attached, library, library_accessible}`:
        - `attached`: list of `{name, title, description, source, files}` (plus
          `id` for Library skills).
        - `library`: list of `{id, name, title, description, attached,
          file_count}` (plus which agent last saved it, if any) when
          accessible, else `[]`.
        - `library_accessible`: whether this agent may view and manage its
          owner's Library skills.

    """
    agent_id = get_agent_id()
    protocol = get_protocol()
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
        attached_by_slug = {b.skill.slug: b for b in bundles}
        attached_ids = {b.skill.id for b in bundles}

        attached_out: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for entry in base_skills:
            slug = str(entry.get("name") or "")
            if not slug or slug in seen_names:
                continue
            seen_names.add(slug)
            raw_files = entry.get("files")
            extra_paths = (
                sorted(str(k) for k in raw_files if isinstance(k, str))
                if isinstance(raw_files, dict)
                else []
            )
            attached_out.append(
                {
                    "name": slug,
                    "title": str(entry.get("title") or slug),
                    "description": str(entry.get("description") or ""),
                    "source": "built_in",
                    "files": extra_paths,
                }
            )
        for slug, bundle in sorted(attached_by_slug.items()):
            if slug in seen_names:
                continue
            seen_names.add(slug)
            attached_out.append(
                {
                    "id": bundle.skill.id,
                    "name": bundle.skill.slug,
                    "title": bundle.skill.title,
                    "description": bundle.skill.description,
                    "source": "library",
                    "files": sorted(bundle.files.keys()),
                }
            )

        owner_id = await acting_owner_id(session, agent)
        library_accessible = owner_id is not None and not await others_can_address(
            session, agent
        )
        library_out: list[dict[str, Any]] = []
        if library_accessible and owner_id is not None:
            owner_skills = await _SKILL_STORE.list_for_user(session, owner_id)
            file_counts = await _SKILL_STORE.file_counts(
                session, [s.id for s in owner_skills]
            )
            for s in owner_skills:
                library_out.append(
                    {
                        "id": s.id,
                        "name": s.slug,
                        "title": s.title,
                        "description": s.description,
                        "attached": s.id in attached_ids,
                        "file_count": file_counts.get(s.id, 1),
                        "saved_by_agent_id": s.saved_by_agent_id,
                    }
                )

        return {
            "attached": attached_out,
            "library": library_out,
            "library_accessible": library_accessible,
        }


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
        else normalize_skill_file_path(path.strip(), allow_main=True)
    )
    agent_id = get_agent_id()
    protocol = get_protocol()
    tenant_id = require_tenant_id()
    result: dict[str, Any] | None = None
    matched_library_skill_id: str | None = None
    matched_is_system = False

    async with tenant_session(protocol.session_factory, tenant_id) as session:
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
        base_names = {
            str(s.get("name") or "") for s in base_skills if isinstance(s, dict)
        }
        bundles = (await _SKILL_STORE.list_bundles_for_agents(session, [agent_id])).get(
            agent_id, []
        )
        library_id_by_slug = {b.skill.slug: b.skill.id for b in bundles}
        wire_attached: list[dict[str, Any]] = []
        for b in bundles:
            try:
                rendered = render_skill_markdown(
                    b.skill.slug, b.skill.description, b.content
                )
            except ValueError:
                logger.warning(
                    "Skipping unrenderable skill %s (%r) while reading skills for agent %s",
                    b.skill.id,
                    b.skill.slug,
                    agent_id,
                    exc_info=True,
                )
                continue
            entry: dict[str, Any] = {"name": b.skill.slug, "content": rendered}
            if b.files:
                entry["files"] = dict(b.files)
            wire_attached.append(entry)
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
                if slug in base_names or slug == "switch":
                    matched_is_system = True
                else:
                    matched_library_skill_id = library_id_by_slug.get(slug)
                result = {
                    "name": slug,
                    "path": SKILL_MAIN_PATH,
                    "content": str(entry.get("content") or ""),
                    "files": sorted(extra_files.keys()),
                }
                break
            if target_path not in extra_files:
                raise ValueError(f"File {target_path!r} not found in skill {slug!r}")
            return {
                "name": slug,
                "path": target_path,
                "content": extra_files[target_path],
            }

    if result is None:
        raise ValueError(f"Skill {slug!r} is not attached to this agent")

    await record_skill_load(
        protocol.session_factory,
        getattr(protocol, "telemetry", None),
        tenant_id=tenant_id,
        agent_id=agent_id,
        slug=slug,
        delivery_route="mcp_read_skill",
        known_library_skill_id=matched_library_skill_id,
        known_is_system=matched_is_system,
    )
    return result


@operation
async def save_skill(
    name: str,
    content: str,
    title: str | None = None,
    description: str | None = None,
    files: dict[str, str] | None = None,
    attach: bool = False,
) -> dict[str, Any]:
    """Create or update a skill in your owner's Switch Library.

    Saves `SKILL.md` (`content`) and optional text companion files (`files`)
    under your owner's Library, tagged as saved by you and recorded in the
    workspace audit log. Never deletes skills.

    When to use:
    - Call when your owner asks you to create or update a reusable skill in
      their Library. Pass `attach=True` to also attach the skill to yourself
      in the same call, or call `attach_skill` afterwards.
    - If a Library skill with `name` already exists for your owner, this
      updates it in place. Passing `files` replaces every companion file on
      that skill; leaving `files` out keeps its existing companion files.

    Access & safety rules:
    - Refused if anyone outside your owner and your owner's own agents can
      address you (or if your addressing policy uses a custom rule naming
      specific agents).
    - If an existing skill with `name` is attached to any agent other than
      you, updating it requires `"can manage agents"` permission.
    - All text is checked by Switch Trust when active for the workspace; if
      Trust blocks or redacts any chunk, the save fails and nothing is written.
    - `SKILL.md` is capped at 64 KB. Companion files must be allowed text/data
      formats (e.g. `.md`, `.txt`, `.json`, `.yaml`, `.csv`, `.sql`) — scripts
      and binaries are refused. At most 20 companion files and 256 KB total per
      skill.

    Args:
        name: Short slug starting with a letter or digit (`a-z`, `0-9`),
            followed by `a-z`, `0-9`, `-`, or `_` (max 64 chars; `switch` is
            reserved), e.g. `release-checklist`.
        content: Markdown body for `SKILL.md` (max 64 KB; with or without YAML
            frontmatter; frontmatter `name` is normalized to `name`).
        title: Optional human-readable display title (defaults to `name` on
            create, or keeps existing title on update).
        description: Optional short summary (max 1024 chars; falls back to
            frontmatter `description` if omitted).
        files: Optional map of relative path -> UTF-8 text content for
            companion files (e.g. `{"references/guide.md": "..."}`). Passing
            this on an update replaces all existing companion files; omitting
            it preserves them.
        attach: If `True`, attach the saved skill to this agent immediately.

    Returns:
        `{id, name, title, description, created, attached, affected_agents,
        file_count, files, trust_status, trust_note}` (where `attached` is
        whether the skill is attached to this agent after the call, and
        `affected_agents` lists the names of agents currently attached to it).

    """
    slug = validate_skill_name(name)
    validate_skill_content(content)

    agent_id = get_agent_id()
    protocol = get_protocol()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        agent = await _load_caller_agent(session, agent_id)
        owner_id = await _require_private_library_access(session, agent)

        existing = await _SKILL_STORE.get_by_owner_slug(session, owner_id, slug)
        is_new = existing is None
        existing_attached_agents: list[Agent] = []
        if existing is not None:
            existing_attached_agents = await _SKILL_STORE.list_skill_agents(
                session, existing.id
            )
            other_agents = [a for a in existing_attached_agents if a.id != agent.id]
            if other_agents and not agent.can_manage_agents:
                names = ", ".join(sorted(a.name for a in other_agents))
                raise ValueError(
                    f"Refused: skill {slug!r} is attached to another agent ({names}), "
                    "so you need 'can manage agents' permission to update it."
                )
            existing_bundle = await _SKILL_STORE.get_bundle(session, existing.id)
            if existing_bundle is None:
                raise ValueError(f"Skill {slug!r} disappeared during save.")
            raw_desc = (
                description
                if description is not None
                else (extract_frontmatter_description(content) or existing.description)
            )
            next_desc = validate_skill_description(raw_desc)
            next_title = (
                (title.strip() or slug) if title is not None else existing.title
            )
            canonical_content = render_skill_markdown(
                slug,
                next_desc,
                content,
                fallback_to_frontmatter=(description is None),
            )
            validate_skill_content(canonical_content)
            next_files = (
                validate_skill_files_for_update(files, existing_bundle.files)
                if files is not None
                else dict(existing_bundle.files)
            )
            validate_skill_total_bytes(canonical_content, next_files)
            target_skill_id = existing.id
        else:
            raw_desc = (
                description
                if description is not None
                else (extract_frontmatter_description(content) or "")
            )
            next_desc = validate_skill_description(raw_desc)
            next_title = (title.strip() or slug) if title is not None else slug
            canonical_content = render_skill_markdown(
                slug,
                next_desc,
                content,
                fallback_to_frontmatter=(description is None),
            )
            validate_skill_content(canonical_content)
            next_files = validate_skill_files(files or {}, strict=True) or {}
            validate_skill_total_bytes(canonical_content, next_files)
            target_skill_id = str(uuid.uuid4())

        # Run chunked Switch Trust before writing anything.
        if isinstance(protocol.trust_client, NullTrustClient):
            verdict = SkillTrustVerdict(status=None, note=None, blocked=False)
        else:
            verdict = await check_skill_trust(
                protocol.trust_client,
                protocol.session_factory,
                tenant_id=tenant_id,
                target_id=target_skill_id,
                slug=slug,
                title=next_title,
                description=next_desc,
                content=canonical_content,
                files=next_files,
            )
            if verdict.blocked:
                raise ValueError(
                    verdict.block_reason or "Switch Trust blocked this skill."
                )

        bundle_sha = skill_bundle_sha256(canonical_content, next_files)
        trust_checked_sha = (
            skill_trust_content_sha256(
                slug=slug,
                title=next_title,
                description=next_desc,
                bundle_sha256=bundle_sha,
            )
            if verdict.status is not None
            else None
        )

        if is_new:
            skill_row = Skill(
                id=target_skill_id,
                tenant_id=tenant_id,
                slug=slug,
                title=next_title,
                description=next_desc,
                owner_id=owner_id,
                trust_status=verdict.status,
                trust_note=verdict.note,
                trust_checked_sha256=trust_checked_sha,
                saved_by_agent_id=agent.id,
            )
            try:
                saved = await _SKILL_STORE.create_with_files(
                    session,
                    skill_row,
                    content=canonical_content,
                    files=next_files,
                )
            except IntegrityError as exc:
                await session.rollback()
                if _is_duplicate_slug_error(exc):
                    raise ValueError(
                        f"A Library skill named {slug!r} already exists (name in use). "
                        "Retry to update it or pick another name."
                    ) from exc
                raise
        else:
            saved = await _SKILL_STORE.update_fields(
                session,
                target_skill_id,
                title=next_title,
                description=next_desc,
                content=canonical_content,
                files=next_files,
                trust_status=verdict.status,
                trust_note=verdict.note,
                trust_checked_sha256=trust_checked_sha,
                saved_by_agent_id=agent.id,
            )

        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=None,
            action=AuditAction.SKILL_SAVED_BY_AGENT,
            target_type="skill",
            target_id=saved.skill.id,
            details={
                "slug": slug,
                "agent_id": agent.id,
                "agent_name": agent.name,
                "created": is_new,
                "file_count": saved.file_count,
                "trust_status": verdict.status,
            },
        )

        affected_agents_by_id: dict[str, str] = {}
        if not is_new:
            attached_agents = await _SKILL_STORE.list_skill_agents(
                session, saved.skill.id
            )
            for a in attached_agents:
                affected_agents_by_id[a.id] = a.name
        is_attached_to_caller = agent.id in affected_agents_by_id
        if attach:
            await _attach_checked(
                session,
                caller=agent,
                target=agent,
                skill=saved.skill,
                nothing_saved=True,
            )
            is_attached_to_caller = True
            affected_agents_by_id[agent.id] = agent.name

        revisions = await notify_agent_skills_changed(
            session, list(affected_agents_by_id.keys())
        )
        await session.commit()
        nudge_after_commit(revisions)

        return {
            "id": saved.skill.id,
            "name": saved.skill.slug,
            "title": saved.skill.title,
            "description": saved.skill.description,
            "created": is_new,
            "attached": is_attached_to_caller,
            "affected_agents": sorted(affected_agents_by_id.values()),
            "file_count": saved.file_count,
            "files": sorted(saved.files.keys()),
            "trust_status": verdict.status,
            "trust_note": verdict.note,
            "saved_by_agent_id": saved.skill.saved_by_agent_id,
        }


@operation
async def attach_skill(
    name: str,
    agent_name: str | None = None,
) -> dict[str, Any]:
    """Attach a skill from your owner's Switch Library to yourself or another of your owner's agents.

    The skill becomes available on the target agent's next message (and via
    `read_skill` immediately). Every attach is recorded in the workspace audit
    log.

    Access rules:
    - Refused if anyone outside your owner and your owner's own agents can
      address you (or if your addressing policy uses a custom rule naming
      specific agents).
    - Omit `agent_name` (or pass your own name) to attach to yourself.
    - Pass another agent's `agent_name` only if you have `"can manage agents"`
      permission and the target agent belongs to your owner.
    - Fails if the target agent already has a built-in skill with the same name
      or would exceed 16 total skills.

    Args:
        name: The Library skill's short name (slug), e.g. `release-checklist`.
        agent_name: Optional name of another agent owned by your owner. Omit to
            attach to yourself.

    Returns:
        `{skill_id, name, agent_id, agent_name, attached, already_attached}`.

    """
    slug = validate_skill_name(name)
    agent_id = get_agent_id()
    protocol = get_protocol()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        caller = await _load_caller_agent(session, agent_id)
        owner_id = await _require_private_library_access(session, caller)
        target = await _resolve_target_agent(session, caller, owner_id, agent_name)

        skill = await _SKILL_STORE.get_by_owner_slug(session, owner_id, slug)
        if skill is None:
            raise ValueError(f"Library skill {slug!r} not found.")

        added = await _attach_checked(
            session, caller=caller, target=target, skill=skill
        )
        revisions = (
            await notify_agent_skills_changed(session, [target.id]) if added else {}
        )
        await session.commit()
        nudge_after_commit(revisions)

        return {
            "skill_id": skill.id,
            "name": skill.slug,
            "agent_id": target.id,
            "agent_name": target.name,
            "attached": True,
            "already_attached": not added,
        }


@operation
async def detach_skill(
    name: str,
    agent_name: str | None = None,
) -> dict[str, Any]:
    """Detach a Library skill from yourself or another of your owner's agents.

    The skill stays in your owner's Library (never deleted); only the
    attachment to the target agent is removed, and the change is recorded in
    the workspace audit log.

    Access rules:
    - Refused if anyone outside your owner and your owner's own agents can
      address you (or if your addressing policy uses a custom rule naming
      specific agents).
    - Omit `agent_name` (or pass your own name) to detach from yourself.
    - Pass another agent's `agent_name` only if you have `"can manage agents"`
      permission and the target agent belongs to your owner.

    Args:
        name: The Library skill's short name (slug), e.g. `release-checklist`.
        agent_name: Optional name of another agent owned by your owner. Omit to
            detach from yourself.

    Returns:
        `{skill_id, name, agent_id, agent_name, detached, was_attached}`.

    """
    slug = validate_skill_name(name)
    agent_id = get_agent_id()
    protocol = get_protocol()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        caller = await _load_caller_agent(session, agent_id)
        owner_id = await _require_private_library_access(session, caller)
        target = await _resolve_target_agent(session, caller, owner_id, agent_name)

        skill = await _SKILL_STORE.get_by_owner_slug(session, owner_id, slug)
        if skill is None:
            raise ValueError(f"Library skill {slug!r} not found.")

        removed = await _SKILL_STORE.detach_from_agent(session, target.id, skill.id)
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=None,
            action=AuditAction.SKILL_DETACHED_BY_AGENT,
            target_type="skill",
            target_id=skill.id,
            details={
                "slug": skill.slug,
                "agent_id": caller.id,
                "agent_name": caller.name,
                "target_agent_id": target.id,
                "target_agent_name": target.name,
                "was_attached": removed,
            },
        )
        revisions = (
            await notify_agent_skills_changed(session, [target.id]) if removed else {}
        )
        await session.commit()
        nudge_after_commit(revisions)

        return {
            "skill_id": skill.id,
            "name": skill.slug,
            "agent_id": target.id,
            "agent_name": target.name,
            "detached": True,
            "was_attached": removed,
        }

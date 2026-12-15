"""`read_skill`: read a Switch skill (SKILL.md or a companion file) attached to this agent."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select

from switch_core.bridges.agent.operations.context import get_agent_id, get_protocol
from switch_core.bridges.agent.operations.registry import operation
from switch_core.db.models import AgentDefinition, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_blob_store import (
    SkillBlobStorageUnavailableError,
    consume_storage_omissions,
)
from switch_core.db.stores.skill_store import SKILL_MAIN_PATH, SkillStore
from switch_core.feature_flags import skills_enabled
from switch_core.skill_validation import (
    log_unrenderable_skill_once,
    merge_assignment_skills,
    normalize_skill_file_path,
    render_skill_markdown_cached,
    validate_skill_name,
)

_SKILL_STORE = SkillStore()
_logger = logging.getLogger(__name__)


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
        has_skills = skills_enabled(protocol.config.feature_flags)
        sharing_on = await _SKILL_STORE.sharing_on(session) if has_skills else False
        try:
            bundles = (
                (
                    await _SKILL_STORE.list_bundles_for_agents(
                        session,
                        [agent_id],
                        sharing_on=sharing_on,
                    )
                ).get(agent_id, [])
                if has_skills
                else []
            )
        except SkillBlobStorageUnavailableError as exc:
            raise RuntimeError(
                "Skill storage is temporarily unavailable. Please try again."
            ) from exc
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

        if has_skills and consume_storage_omissions(session):
            attached = await _SKILL_STORE.list_agent_skills(
                session, agent_id, sharing_on=sharing_on
            )
            if any(s.slug == slug for s in attached):
                raise RuntimeError(
                    f"Some of skill {slug!r}'s files are unavailable in storage. "
                    "Ask your operator to run switch-skill-storage verify."
                )

    raise ValueError(f"Skill {slug!r} is not attached to this agent")

"""`read_skill`: read a Switch skill (SKILL.md or a companion file) attached to this agent."""

from __future__ import annotations

import posixpath
from typing import Any

from sqlalchemy import select

from switch_core.bridges.agent.operations.context import get_agent_id, get_protocol
from switch_core.bridges.agent.operations.registry import operation
from switch_core.db.models import AgentDefinition, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_store import SKILL_MAIN_PATH, SkillStore
from switch_core.skill_validation import render_skill_markdown, validate_skill_name

_SKILL_STORE = SkillStore()


def _normalize_skill_path(path: str | None) -> str:
    if path is None or not path.strip():
        return SKILL_MAIN_PATH
    raw = path.strip()
    if raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise ValueError(f"Invalid skill file path: {path!r}")
    normalized = posixpath.normpath(raw)
    if (
        not normalized
        or normalized in {".", ".."}
        or normalized.startswith("../")
        or normalized.startswith("/")
    ):
        raise ValueError(f"Invalid skill file path: {path!r}")
    if normalized.lower() == "skill.md":
        return SKILL_MAIN_PATH
    return normalized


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
    target_path = _normalize_skill_path(path)
    agent_id = get_agent_id()
    protocol = get_protocol()

    async with tenant_session(
        protocol.session_factory, require_tenant_id()
    ) as session:
        # 1. Check built-in template skills on the agent's definition first
        #    (matching `_merge_assignment_skills` precedence).
        def_row = (
            await session.execute(
                select(AgentDefinition).where(
                    AgentDefinition.tenant_id == require_tenant_id(),
                    AgentDefinition.agent_id == agent_id,
                )
            )
        ).scalar_one_or_none()
        if def_row is not None and isinstance(def_row.definition, dict):
            for entry in def_row.definition.get("skills") or []:
                if isinstance(entry, dict) and entry.get("name") == slug:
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
                        raise ValueError(
                            f"File {target_path!r} not found in skill {slug!r}"
                        )
                    return {
                        "name": slug,
                        "path": target_path,
                        "content": extra_files[target_path],
                    }

        # 2. Check attached Library skills.
        bundles = (
            await _SKILL_STORE.list_bundles_for_agents(session, [agent_id])
        ).get(agent_id, [])
        for bundle in bundles:
            if bundle.skill.slug == slug:
                if target_path == SKILL_MAIN_PATH:
                    return {
                        "name": slug,
                        "path": SKILL_MAIN_PATH,
                        "content": render_skill_markdown(
                            bundle.skill.slug,
                            bundle.skill.description,
                            bundle.content,
                        ),
                        "files": sorted(bundle.files.keys()),
                    }
                if target_path not in bundle.files:
                    raise ValueError(
                        f"File {target_path!r} not found in skill {slug!r}"
                    )
                return {
                    "name": slug,
                    "path": target_path,
                    "content": bundle.files[target_path],
                }

    raise ValueError(f"Skill {slug!r} is not attached to this agent")

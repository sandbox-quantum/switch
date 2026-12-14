"""Template skill parsing, preview planning, Trust checking, import, and official updates.

Supports two forms inside a template agent's ``skills:`` list:
- Named skill references (``skills: ["release-checklist"]``), resolved system-first
  then against the runner's Library.
- Inline skill bundles (``skills: [{ name, content, title?, description?, files? }]``),
  validated and checked by Switch Trust before any agents or rooms are created,
  then imported into the runner's Library and attached between agent creation
  and listening.

``switch-buddy``'s bundled system skills remain system skills on ``AgentDefinition``
and are never imported into the Library.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Skill
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_store import SkillStore
from switch_core.official_templates import (
    OfficialTemplate,
    is_official,
    official_template,
    official_templates,
)
from switch_core.rooms_yaml import interpolate
from switch_core.skill_validation import (
    MAX_SKILL_BYTES,
    MAX_SKILLS,
    compute_skill_bundle_sha256,
    extract_frontmatter_description,
    render_skill_markdown,
    validate_skill_content,
    validate_skill_description,
    validate_skill_files,
    validate_skill_name,
    validate_skill_total_bytes,
)
from switch_core.skills_service import (
    SkillAttachConflictError,
    SkillAttachLimitError,
    attach_skill_to_agent_checked,
    notify_agent_skills_changed,
    nudge_after_commit,
)
from switch_core.system_skills import load_template_system_skills
from switch_core.template_v2 import compile_v2, is_v2
from switch_core.trust.client import Role
from switch_core.trust.skills import SkillTrustBlockedError, check_skill_bundle_trust

if TYPE_CHECKING:
    from switch_core.template_runs import NewAgentPlan

logger = logging.getLogger(__name__)

_SKILL_STORE = SkillStore()

BUDDY_TEMPLATE_ID = "official:switch-buddy"

SkillPlanStatus = Literal[
    "new", "clash", "reused", "from_library", "built_in", "not_found"
]

_VALID_RESOLUTIONS = frozenset({"suffix", "use_existing"})
_MAX_SHA_HISTORY = 16


@dataclass(frozen=True)
class TemplateSkillSpec:
    """One skill entry declared on an agent in a template YAML."""

    kind: Literal["named", "inline"]
    name: str
    content: str = ""
    title: str | None = None
    description: str | None = None
    files: dict[str, str] | None = None
    legacy_inline: bool = False


@dataclass(frozen=True)
class SkillPlanRow:
    """Preview row for one skill on one template agent."""

    slug: str
    status: SkillPlanStatus
    suggested_slug: str | None = None
    existing_skill_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "status": self.status,
            "suggested_slug": self.suggested_slug,
            "existing_skill_id": self.existing_skill_id,
        }


@dataclass(frozen=True)
class AgentSkillPlan:
    """Preview rows grouped under one template agent."""

    agent_slot: str
    agent_name: str
    skills: tuple[SkillPlanRow, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_slot": self.agent_slot,
            "agent_name": self.agent_name,
            "skills": [row.as_dict() for row in self.skills],
        }


@dataclass(frozen=True)
class _ValidatedInlineSkill:
    key: str
    title: str
    description: str
    canonical_content: str
    files: dict[str, str]
    bundle_sha: str
    template_sha: str
    trust_status: str | None
    trust_note: str | None


@dataclass(frozen=True)
class PreparedTemplateSkills:
    """Validated and Trust-checked template skills ready to import after agent creation."""

    updated_plans: list[NewAgentPlan]
    validated_inline: dict[str, _ValidatedInlineSkill]
    named_library_ids_by_slot: dict[str, list[str]]
    inline_keys_by_slot: dict[str, list[str]]
    template_id: str | None
    template_slug: str
    template_revision: int | None
    skill_resolutions: dict[str, str]


class TemplateSkillTrustBlockedError(ValueError):
    """Raised when Switch Trust refuses an inline skill inside a template."""

    def __init__(self, slug: str, reason: str = "") -> None:
        super().__init__(
            f"Switch Trust stopped the skill {slug} in this template, so nothing was created."
        )
        self.slug = slug
        self.reason = reason


class TemplateSkillMissingError(ValueError):
    """Raised when a template references a named skill the runner does not have."""

    def __init__(self, slug: str) -> None:
        super().__init__(f"{slug} isn't in your Library.")
        self.slug = slug


class TemplateSkillConflictError(ValueError):
    """Raised when two agents in the same template declare conflicting inline skills."""


class TemplateSkillConcurrentImportError(ValueError):
    """Raised when a concurrent run imports the same template skill simultaneously."""


def _is_unique_violation(exc: IntegrityError) -> bool:
    orig = getattr(exc, "orig", None)
    return (
        getattr(orig, "sqlstate", None) == "23505"
        or getattr(orig, "pgcode", None) == "23505"
    )


def compute_template_skill_sha256(
    title: str, canonical_content: str, files: dict[str, str]
) -> str:
    """Hash covering title, SKILL.md, and companion files so title edits count as edits."""
    bundle_sha = compute_skill_bundle_sha256(canonical_content, files)
    h = hashlib.sha256()
    h.update(title.encode("utf-8"))
    h.update(b"\0")
    h.update(bundle_sha.encode("ascii"))
    return h.hexdigest()


def format_template_sha(
    revision: int | None, sha: str, prev_shas: Sequence[str] = ()
) -> str:
    """Encode `(revision, current_sha, seen_previous_shas)` for forward-only updates."""
    base = f"v{revision}:{sha}" if revision is not None else sha
    kept = [p for p in prev_shas if p and p != sha][:_MAX_SHA_HISTORY]
    if kept:
        return f"{base}|{','.join(kept)}"
    return base


def parse_template_sha(
    raw: str | None,
) -> tuple[int | None, str | None, tuple[str, ...]]:
    if not raw:
        return None, None, ()
    main_part, _, hist_part = raw.partition("|")
    prev = tuple(p for p in hist_part.split(",") if p) if hist_part else ()
    if main_part.startswith("v") and ":" in main_part:
        prefix, rest = main_part.split(":", 1)
        try:
            return int(prefix[1:]), rest, prev
        except ValueError:
            return None, main_part, prev
    return None, main_part, prev


@lru_cache(maxsize=1)
def known_system_skills() -> dict[str, dict[str, str]]:
    """Map system skill slug -> `{name, content}` across bundled official templates."""
    out: dict[str, dict[str, str]] = {}
    root = Path(__file__).resolve().parent / "official_templates"
    if not root.is_dir():
        return out
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        for entry in load_template_system_skills(folder):
            name = entry.get("name")
            if name and name not in out:
                out[name] = entry
    return out


@lru_cache(maxsize=1)
def official_templates_with_inline_skills() -> tuple[OfficialTemplate, ...]:
    """Return official templates (other than switch-buddy) that declare inline skills."""
    result: list[OfficialTemplate] = []
    for template in official_templates():
        if is_buddy_template(template.id):
            continue
        agent_skills = extract_agent_skills_from_yaml(template.content)
        if any(
            spec.kind == "inline"
            for _slot, _name, specs in agent_skills
            for spec in specs
        ):
            result.append(template)
    return tuple(result)


def is_buddy_template(template_id: str | None) -> bool:
    return template_id == BUDDY_TEMPLATE_ID


def strip_inline_skills_from_plan(plan: NewAgentPlan) -> NewAgentPlan:
    """Keep only resolved built-in system skills on `AgentDefinition.skills`."""
    if not plan.skill_specs:
        return plan
    sys_skills = known_system_skills()
    resolved_sys = tuple(
        sys_skills[spec.name]
        for spec in plan.skill_specs
        if spec.kind == "named" and spec.name in sys_skills
    )
    return dataclass_replace(plan, skills=resolved_sys)


def template_slug_for_clash(template_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", template_name.lower()).strip("-")
    return slug or "template"


def suggest_clash_slug(slug: str, template_name: str, taken_slugs: set[str]) -> str:
    """Compute `<slug>-<template-slug>` (truncated to 64 chars, deduped if taken)."""
    tslug = template_slug_for_clash(template_name)
    suffix = f"-{tslug}"
    max_base = max(1, 64 - len(suffix))
    candidate = f"{slug[:max_base].rstrip('-')}{suffix}"
    if candidate not in taken_slugs:
        return candidate
    for n in range(2, 100):
        num_suffix = f"-{n}"
        base_len = max(1, 64 - len(num_suffix))
        cand_n = f"{candidate[:base_len].rstrip('-')}{num_suffix}"
        if cand_n not in taken_slugs:
            return cand_n
    return candidate


def parse_template_skill_entries(
    raw_skills: Any,
) -> tuple[list[TemplateSkillSpec], str | None]:
    """Parse an agent's ``skills:`` YAML list into ``TemplateSkillSpec`` entries."""
    if raw_skills is None:
        return [], None
    if not isinstance(raw_skills, list):
        return [], "skills is not a list."
    specs: list[TemplateSkillSpec] = []
    for item in raw_skills:
        if isinstance(item, str):
            raw_name = item.strip()
            if not raw_name:
                return [], "each named skill must be a non-empty short name."
            try:
                slug = validate_skill_name(raw_name)
            except ValueError as exc:
                return [], str(exc)
            specs.append(TemplateSkillSpec(kind="named", name=slug))
            continue
        if (
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and isinstance(item.get("content"), str)
            and item["name"].strip()
        ):
            unknown_keys = set(item.keys()) - {
                "name",
                "content",
                "title",
                "description",
                "files",
            }
            if unknown_keys:
                return (
                    [],
                    f"skill {item['name'].strip()!r}: unknown fields {', '.join(sorted(unknown_keys))}.",
                )
            try:
                slug = validate_skill_name(item["name"].strip())
            except ValueError as exc:
                return [], str(exc)
            title = item.get("title")
            if title is not None and not isinstance(title, str):
                return [], f"skill {slug!r}: title must be a string."
            desc = item.get("description")
            if desc is not None and not isinstance(desc, str):
                return [], f"skill {slug!r}: description must be a string."
            raw_files = item.get("files")
            files: dict[str, str] | None = None
            if raw_files is not None:
                if not isinstance(raw_files, dict) or not all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in raw_files.items()
                ):
                    return (
                        [],
                        f"skill {slug!r}: files must be a mapping of path to text.",
                    )
                files = dict(raw_files)
            legacy_inline = title is None and desc is None and raw_files is None
            specs.append(
                TemplateSkillSpec(
                    kind="inline",
                    name=slug,
                    content=item["content"],
                    title=title.strip()
                    if isinstance(title, str) and title.strip()
                    else None,
                    description=desc,
                    files=files,
                    legacy_inline=legacy_inline,
                )
            )
            continue
        return (
            [],
            "each skill must be a short-name string or a mapping with string name and content.",
        )
    return specs, None


def _default_param_values(
    parsed: dict[str, Any], inputs: dict[str, Any]
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    params = parsed.get("params")
    if isinstance(params, dict):
        for name, spec in params.items():
            if not isinstance(spec, dict):
                continue
            default = spec.get("default")
            if isinstance(default, list):
                first = next(
                    (
                        x
                        for x in default
                        if isinstance(x, str) and not x.startswith("$")
                    ),
                    "",
                )
                values[str(name)] = first
            elif default is not None:
                values[str(name)] = default
    for k, v in inputs.items():
        if v is not None and v != "":
            values[k] = v
    return values


def _extract_entries_from_v1_dict(
    parsed: dict[str, Any],
    values: dict[str, Any],
    filled: dict[str, str],
) -> list[tuple[str, str, list[TemplateSkillSpec]]]:
    raw_entries: list[dict[str, Any]] = []
    if isinstance(parsed.get("agent"), dict):
        raw_entries.append(parsed["agent"])
    agents = parsed.get("agents")
    if isinstance(agents, list):
        raw_entries.extend(e for e in agents if isinstance(e, dict))
    elif isinstance(agents, dict):
        for key, e in agents.items():
            if isinstance(e, dict):
                raw_entries.append({"name": str(key), **e})

    result: list[tuple[str, str, list[TemplateSkillSpec]]] = []
    for idx, entry in enumerate(raw_entries):
        written = str(entry.get("name") or "")
        resolved = str(interpolate(written, values)) if written else ""
        slot = resolved or written or f"agent {idx + 1}"
        if filled.get(written) or filled.get(resolved) or filled.get(slot):
            continue
        raw_skills = entry.get("skills")
        if not raw_skills:
            continue
        specs, err = parse_template_skill_entries(raw_skills)
        if err is not None:
            raise ValueError(f"{slot}: {err}")
        if not specs:
            continue
        raw_display = entry.get("display_name")
        display = str(interpolate(str(raw_display), values)) if raw_display else ""
        agent_name = display or resolved or written or slot
        result.append((slot, agent_name, specs))
    return result


def extract_agent_skills_for_preview(
    document: str,
    *,
    inputs: dict[str, Any] | None = None,
    filled: dict[str, str] | None = None,
) -> list[tuple[str, str, list[TemplateSkillSpec]]]:
    """Extract `(planner_slot, agent_name, skill_specs)` honouring v2 `if:`, `params`, and `filled`.

    Raises `ValueError` on invalid YAML or malformed `skills:` entries so preview
    reports errors instead of silently showing no skills.
    """
    try:
        parsed = yaml.safe_load(document)
    except yaml.YAMLError as exc:
        raise ValueError(f"Template YAML could not be parsed: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Template document must be a YAML mapping.")

    values = _default_param_values(parsed, inputs or {})
    filled_map = filled or {}

    if is_v2(parsed):
        compiled = compile_v2(document, inputs or {}, {})
        v1_parsed = yaml.safe_load(compiled.document)
        if not isinstance(v1_parsed, dict):
            return []
        resolved_filled = {
            compiled.names.get(k, k): v for k, v in filled_map.items()
        }
        v1_values = _default_param_values(v1_parsed, compiled.inputs)
        return _extract_entries_from_v1_dict(v1_parsed, v1_values, resolved_filled)

    return _extract_entries_from_v1_dict(parsed, values, filled_map)


def extract_agent_skills_from_yaml(
    document: str,
) -> list[tuple[str, str, list[TemplateSkillSpec]]]:
    """Best-effort extraction of `(slot, agent_name, skill_specs)` from a template YAML."""
    try:
        parsed = yaml.safe_load(document)
    except yaml.YAMLError:
        return []
    if not isinstance(parsed, dict):
        return []

    entries: list[tuple[str, dict[str, Any]]] = []
    resources = parsed.get("resources")
    if isinstance(resources, dict):
        for key, entry in resources.items():
            if isinstance(entry, dict) and entry.get("type") == "agent":
                entries.append((str(key), entry))
    else:
        single_agent = parsed.get("agent")
        if isinstance(single_agent, dict):
            slot = str(single_agent.get("name") or "agent")
            entries.append((slot, single_agent))
        agents = parsed.get("agents")
        if isinstance(agents, dict):
            for slot, entry in agents.items():
                if isinstance(entry, dict):
                    entries.append((str(slot), entry))
        elif isinstance(agents, list):
            for idx, entry in enumerate(agents):
                if isinstance(entry, dict):
                    slot = str(entry.get("name") or f"agent {idx + 1}")
                    entries.append((slot, entry))

    result: list[tuple[str, str, list[TemplateSkillSpec]]] = []
    for slot, entry in entries:
        raw_skills = entry.get("skills")
        if not raw_skills:
            continue
        specs, err = parse_template_skill_entries(raw_skills)
        if err or not specs:
            continue
        agent_name = str(entry.get("display_name") or entry.get("name") or slot)
        result.append((slot, agent_name, specs))
    return result


async def build_template_skill_plan(
    session: AsyncSession,
    *,
    owner_id: str,
    template_id: str | None,
    template_slug: str,
    agent_skills: list[tuple[str, str, list[TemplateSkillSpec]]],
) -> list[AgentSkillPlan]:
    """Compute the preview ``skill_plan`` for every agent in a template."""
    if is_buddy_template(template_id):
        return []

    sys_skills = known_system_skills()
    owner_skills = await _SKILL_STORE.list_for_user(session, owner_id)
    by_slug: dict[str, Skill] = {s.slug: s for s in owner_skills}
    by_template_key: dict[str, Skill] = {
        s.template_skill_key: s
        for s in owner_skills
        if template_id and s.template_id == template_id and s.template_skill_key
    }
    taken_slugs = set(by_slug.keys())

    plans: list[AgentSkillPlan] = []
    for slot, agent_name, specs in agent_skills:
        rows: list[SkillPlanRow] = []
        seen_in_agent: set[str] = set()
        for spec in specs:
            if spec.name in seen_in_agent:
                raise ValueError(
                    f"Agent {agent_name!r} lists duplicate skill '{spec.name}'."
                )
            seen_in_agent.add(spec.name)

            if spec.kind == "named":
                if spec.name in sys_skills:
                    rows.append(SkillPlanRow(slug=spec.name, status="built_in"))
                elif spec.name in by_slug:
                    rows.append(
                        SkillPlanRow(
                            slug=spec.name,
                            status="from_library",
                            existing_skill_id=by_slug[spec.name].id,
                        )
                    )
                else:
                    rows.append(SkillPlanRow(slug=spec.name, status="not_found"))
                continue

            if spec.name in by_template_key:
                rows.append(
                    SkillPlanRow(
                        slug=spec.name,
                        status="reused",
                        existing_skill_id=by_template_key[spec.name].id,
                    )
                )
            elif spec.name in by_slug:
                suggested = suggest_clash_slug(spec.name, template_slug, taken_slugs)
                rows.append(
                    SkillPlanRow(
                        slug=spec.name,
                        status="clash",
                        suggested_slug=suggested,
                        existing_skill_id=by_slug[spec.name].id,
                    )
                )
            else:
                rows.append(SkillPlanRow(slug=spec.name, status="new"))

        if rows:
            plans.append(
                AgentSkillPlan(
                    agent_slot=slot,
                    agent_name=agent_name,
                    skills=tuple(rows),
                )
            )
    return plans


def _validate_inline_spec(
    spec: TemplateSkillSpec,
) -> tuple[str, str, str, dict[str, str], str, str]:
    if spec.legacy_inline:
        if len(spec.content.encode("utf-8")) > MAX_SKILL_BYTES:
            raise ValueError(
                f"Skill {spec.name!r} exceeds the {MAX_SKILL_BYTES} byte limit."
            )
        desc = extract_frontmatter_description(spec.content) or ""
        canonical = spec.content
        norm_files: dict[str, str] = {}
        title = spec.name
    else:
        desc = validate_skill_description(
            spec.description
            if spec.description is not None
            else extract_frontmatter_description(spec.content)
        )
        canonical = render_skill_markdown(
            spec.name,
            desc,
            spec.content,
            fallback_to_frontmatter=not bool(desc),
        )
        validate_skill_content(canonical)
        norm_files = validate_skill_files(spec.files, enforce_allowlist=True) or {}
        validate_skill_total_bytes(canonical, norm_files)
        title = spec.title or spec.name

    bundle_sha = compute_skill_bundle_sha256(canonical, norm_files)
    template_sha = compute_template_skill_sha256(title, canonical, norm_files)
    return title, desc, canonical, norm_files, bundle_sha, template_sha


def _resolution_for(resolutions: dict[str, str], slot: str, slug: str) -> str:
    return resolutions.get(f"{slot}:{slug}") or resolutions.get(slug) or "suffix"


async def validate_and_trust_template_skills(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    owner_id: str,
    template_id: str | None,
    template_slug: str,
    plans: Sequence[NewAgentPlan],
    skill_resolutions: dict[str, str] | None = None,
    trust_role: Role = "user",
    trust_exempt_official: bool = False,
) -> PreparedTemplateSkills:
    """Validate and Switch-Trust-check skills from compiled `NewAgentPlan`s without writing to DB.

    `trust_exempt_official` must ONLY be set to True when the server itself
    loaded and vouched for the official template's content.
    """
    resolutions = dict(skill_resolutions or {})
    if trust_exempt_official and is_buddy_template(template_id):
        if resolutions:
            raise ValueError(
                f"Unknown skill resolution key {next(iter(resolutions))!r}."
            )
        return PreparedTemplateSkills(
            updated_plans=list(plans),
            validated_inline={},
            named_library_ids_by_slot={},
            inline_keys_by_slot={},
            template_id=template_id,
            template_slug=template_slug,
            template_revision=None,
            skill_resolutions=resolutions,
        )

    official = bool(trust_exempt_official and template_id and is_official(template_id))
    template_revision: int | None = None
    if official and template_id:
        off = official_template(template_id)
        if off is not None:
            template_revision = off.version

    sys_skills = known_system_skills()
    async with tenant_session(session_factory, tenant_id) as session:
        owner_skills = await _SKILL_STORE.list_for_user(session, owner_id)
    by_slug: dict[str, Skill] = {s.slug: s for s in owner_skills}

    # Pass 1: validate all specs, duplicates, built-in clashes, 16-skill cap,
    # missing named skills, cross-agent conflicts, and skill_resolutions BEFORE Trust.
    pending_inline: dict[str, tuple[str, str, str, dict[str, str], str, str]] = {}
    named_library_ids_by_slot: dict[str, list[str]] = {}
    inline_keys_by_slot: dict[str, list[str]] = {}
    system_by_slot: dict[str, list[dict[str, str]]] = {}
    valid_resolution_keys: set[str] = set()

    for ap in plans:
        if not ap.skill_specs:
            continue
        slot_sys: list[dict[str, str]] = []
        slot_named_lib: list[str] = []
        slot_inline_keys: list[str] = []
        seen_in_slot: set[str] = set()

        for spec in ap.skill_specs:
            if spec.name in seen_in_slot:
                raise ValueError(
                    f"Agent {ap.name!r} lists duplicate skill '{spec.name}'."
                )
            seen_in_slot.add(spec.name)

            if spec.kind == "named":
                if spec.name in sys_skills:
                    slot_sys.append(sys_skills[spec.name])
                elif spec.name in by_slug:
                    slot_named_lib.append(by_slug[spec.name].id)
                else:
                    raise TemplateSkillMissingError(spec.name)
                continue

            parsed_inline = _validate_inline_spec(spec)
            prev = pending_inline.get(spec.name)
            if prev is not None:
                if prev[5] != parsed_inline[5]:
                    raise TemplateSkillConflictError(
                        f"Template defines conflicting inline skills named {spec.name!r} "
                        "on different agents."
                    )
            else:
                pending_inline[spec.name] = parsed_inline

            slot_inline_keys.append(spec.name)
            valid_resolution_keys.add(spec.name)
            valid_resolution_keys.add(f"{ap.slot}:{spec.name}")

        sys_names = {s["name"] for s in slot_sys if s.get("name")}
        for key in slot_inline_keys:
            if key in sys_names:
                raise SkillAttachConflictError(
                    f"Agent {ap.name!r} already has a built-in skill named '{key}'"
                )
        total_skills = len(sys_names) + len(slot_named_lib) + len(slot_inline_keys)
        if total_skills > MAX_SKILLS:
            raise SkillAttachLimitError(
                f"An agent can have at most {MAX_SKILLS} skills total "
                "(including built-in template skills)"
            )

        if slot_sys:
            system_by_slot[ap.slot] = slot_sys
        if slot_named_lib:
            named_library_ids_by_slot[ap.slot] = slot_named_lib
        if slot_inline_keys:
            inline_keys_by_slot[ap.slot] = slot_inline_keys

    for res_key, res_val in resolutions.items():
        if res_val not in _VALID_RESOLUTIONS:
            raise ValueError(
                f"Invalid skill resolution {res_val!r} for {res_key!r}; "
                "expected 'suffix' or 'use_existing'."
            )
        if res_key not in valid_resolution_keys:
            raise ValueError(f"Unknown skill resolution key {res_key!r}.")

    # Pass 2: run Switch Trust only after all local validation passes.
    validated_inline: dict[str, _ValidatedInlineSkill] = {}
    for slug, (
        title,
        desc,
        canonical,
        norm_files,
        bundle_sha,
        template_sha,
    ) in pending_inline.items():
        trust_status: str | None = None
        trust_note: str | None = None
        if not official:
            try:
                outcome = await check_skill_bundle_trust(
                    sessions=session_factory,
                    tenant_id=tenant_id,
                    slug=slug,
                    title=title,
                    description=desc,
                    content=canonical,
                    files=norm_files,
                    role=trust_role,
                )
                trust_status = outcome.status
                trust_note = outcome.note
            except SkillTrustBlockedError as exc:
                raise TemplateSkillTrustBlockedError(slug, exc.message) from exc

        validated_inline[slug] = _ValidatedInlineSkill(
            key=slug,
            title=title,
            description=desc,
            canonical_content=canonical,
            files=norm_files,
            bundle_sha=bundle_sha,
            template_sha=template_sha,
            trust_status=trust_status,
            trust_note=trust_note,
        )

    updated_plans = [
        dataclass_replace(ap, skills=tuple(system_by_slot.get(ap.slot, ())))
        if ap.skill_specs
        else ap
        for ap in plans
    ]

    return PreparedTemplateSkills(
        updated_plans=updated_plans,
        validated_inline=validated_inline,
        named_library_ids_by_slot=named_library_ids_by_slot,
        inline_keys_by_slot=inline_keys_by_slot,
        template_id=template_id,
        template_slug=template_slug,
        template_revision=template_revision,
        skill_resolutions=resolutions,
    )


async def import_and_attach_template_skills(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    owner_id: str,
    prepared: PreparedTemplateSkills,
    created_agents: Sequence[dict[str, Any]],
) -> list[dict[str, str]]:
    """Import prepared inline skills and attach all Library skills to created agents."""
    if (
        not prepared.validated_inline
        and not prepared.named_library_ids_by_slot
        and not prepared.inline_keys_by_slot
    ):
        return []

    imported_summary: list[dict[str, str]] = []
    attached_agent_ids: list[str] = []

    try:
        async with tenant_session(session_factory, tenant_id) as session:
            owner_skills = await _SKILL_STORE.list_for_user(session, owner_id)
            by_slug: dict[str, Skill] = {s.slug: s for s in owner_skills}
            by_template_key: dict[str, Skill] = {
                s.template_skill_key: s
                for s in owner_skills
                if prepared.template_id
                and s.template_id == prepared.template_id
                and s.template_skill_key
            }
            taken_slugs = set(by_slug.keys())
            resolved_inline_by_slot_key: dict[tuple[str, str], Skill] = {}
            created_in_run_by_choice: dict[tuple[str, str], Skill] = {}

            for created in created_agents:
                slot = str(created.get("slot") or "")
                aid = str(created.get("agent_id") or "")
                if not aid:
                    continue
                slot_keys = prepared.inline_keys_by_slot.get(slot, [])
                for key in slot_keys:
                    if key in by_template_key:
                        resolved_inline_by_slot_key[(slot, key)] = by_template_key[key]
                        continue

                    choice = _resolution_for(prepared.skill_resolutions, slot, key)
                    if key in by_slug and choice == "use_existing":
                        existing_skill = by_slug[key]
                        resolved_inline_by_slot_key[(slot, key)] = existing_skill
                        imported_summary.append(
                            {
                                "slug": existing_skill.slug,
                                "id": existing_skill.id,
                                "status": "reused",
                            }
                        )
                        continue

                    if (key, choice) in created_in_run_by_choice:
                        resolved_inline_by_slot_key[(slot, key)] = (
                            created_in_run_by_choice[(key, choice)]
                        )
                        continue

                    v = prepared.validated_inline[key]
                    if prepared.template_id is None:
                        same_import = next(
                            (
                                s
                                for s in owner_skills
                                if s.template_id is None
                                and s.template_skill_key == key
                                and parse_template_sha(s.template_content_sha256)[1]
                                == v.template_sha
                            ),
                            None,
                        )
                        if same_import is not None:
                            resolved_inline_by_slot_key[(slot, key)] = same_import
                            imported_summary.append(
                                {
                                    "slug": same_import.slug,
                                    "id": same_import.id,
                                    "status": "reused",
                                }
                            )
                            continue

                    final_slug = (
                        suggest_clash_slug(key, prepared.template_slug, taken_slugs)
                        if key in by_slug
                        else key
                    )
                    taken_slugs.add(final_slug)
                    canonical = v.canonical_content
                    bundle_sha = v.bundle_sha
                    if final_slug != key and canonical.lstrip().startswith("---"):
                        canonical = render_skill_markdown(
                            final_slug,
                            v.description,
                            canonical,
                            fallback_to_frontmatter=not bool(v.description),
                        )
                        bundle_sha = compute_skill_bundle_sha256(canonical, v.files)

                    skill_row = Skill(
                        tenant_id=tenant_id,
                        slug=final_slug,
                        title=v.title,
                        description=v.description,
                        owner_id=owner_id,
                        source_kind="template",
                        imported_content_sha256=bundle_sha,
                        template_id=prepared.template_id,
                        template_skill_key=key,
                        template_content_sha256=format_template_sha(
                            prepared.template_revision, v.template_sha
                        ),
                        template_update_available=False,
                        trust_status=v.trust_status,
                        trust_note=v.trust_note,
                    )
                    bundle = await _SKILL_STORE.create_with_files(
                        session, skill_row, content=canonical, files=v.files
                    )
                    by_slug[final_slug] = bundle.skill
                    if prepared.template_id:
                        by_template_key[key] = bundle.skill
                    created_in_run_by_choice[(key, choice)] = bundle.skill
                    resolved_inline_by_slot_key[(slot, key)] = bundle.skill
                    imported_summary.append(
                        {
                            "slug": bundle.skill.slug,
                            "id": bundle.skill.id,
                            "status": "created",
                        }
                    )

                skills_to_attach: list[Skill] = []
                seen_ids: set[str] = set()
                for sid in prepared.named_library_ids_by_slot.get(slot, []):
                    sk = next((s for s in owner_skills if s.id == sid), None)
                    if sk is not None and sk.id not in seen_ids:
                        seen_ids.add(sk.id)
                        skills_to_attach.append(sk)
                for key in slot_keys:
                    sk = resolved_inline_by_slot_key.get((slot, key))
                    if sk is not None and sk.id not in seen_ids:
                        seen_ids.add(sk.id)
                        skills_to_attach.append(sk)

                agent_changed = False
                for sk in skills_to_attach:
                    if await attach_skill_to_agent_checked(
                        session, aid, sk, store=_SKILL_STORE
                    ):
                        agent_changed = True
                if agent_changed:
                    attached_agent_ids.append(aid)

            revisions = await notify_agent_skills_changed(session, attached_agent_ids)
            await session.commit()
            nudge_after_commit(revisions, tenant_id=tenant_id)
    except IntegrityError as exc:
        if _is_unique_violation(exc):
            raise TemplateSkillConcurrentImportError(
                "Another run imported this template's skills at the same time. Try again."
            ) from exc
        raise

    return imported_summary


async def undo_created_template_skills(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    created_skill_ids: Sequence[str],
) -> None:
    """Best-effort delete of Library skills newly created during a run that was undone."""
    if not created_skill_ids:
        return
    try:
        async with tenant_session(session_factory, tenant_id) as session:
            for sid in created_skill_ids:
                await _SKILL_STORE.delete(session, sid)
            await session.commit()
    except Exception:
        logger.exception(
            "Could not remove newly imported template skills %s during undo",
            list(created_skill_ids),
        )


async def update_official_template_imported_skills(
    session: AsyncSession,
    *,
    template_id: str,
    document: str,
    template_revision: int | None = None,
) -> tuple[int, list[str], dict[str, int]]:
    """Bring Library skills imported from an official template up to its current revision.

    Forward-only by revision AND by previously seen content hashes, so an older
    pod restarting will never move a copy back to content it already moved past
    (even for room templates whose `version` stays 1).
    """
    if is_buddy_template(template_id):
        return 0, [], {}

    agent_skills = extract_agent_skills_from_yaml(document)
    inline_by_key: dict[str, TemplateSkillSpec] = {}
    for _slot, _name, specs in agent_skills:
        for spec in specs:
            if spec.kind == "inline" and spec.name not in inline_by_key:
                inline_by_key[spec.name] = spec

    if not inline_by_key:
        return 0, [], {}

    imported_rows = await _SKILL_STORE.list_for_template(session, template_id)
    if not imported_rows:
        return 0, [], {}

    changed_count = 0
    affected_agent_ids: list[str] = []

    for skill in imported_rows:
        key = skill.template_skill_key
        if not key or key not in inline_by_key:
            continue
        spec = inline_by_key[key]
        bundle = await _SKILL_STORE.get_bundle(session, skill.id)
        if bundle is None:
            continue

        stored_rev, stored_sha, prev_shas = parse_template_sha(
            skill.template_content_sha256
        )
        if (
            stored_rev is not None
            and template_revision is not None
            and template_revision < stored_rev
        ):
            continue

        title, desc, new_canonical, new_files, new_bundle_sha, new_template_sha = (
            _validate_inline_spec(spec)
        )
        if skill.slug != key and new_canonical.lstrip().startswith("---"):
            new_canonical = render_skill_markdown(
                skill.slug,
                desc,
                new_canonical,
                fallback_to_frontmatter=not bool(desc),
            )
            new_bundle_sha = compute_skill_bundle_sha256(new_canonical, new_files)

        if stored_sha == new_template_sha or new_template_sha in prev_shas:
            continue

        compare_content = bundle.content
        if skill.slug != key and compare_content.lstrip().startswith("---"):
            compare_content = render_skill_markdown(
                key,
                skill.description,
                compare_content,
                fallback_to_frontmatter=not bool(skill.description),
            )
        current_template_sha = compute_template_skill_sha256(
            skill.title, compare_content, bundle.files
        )
        if stored_sha is not None and current_template_sha == stored_sha:
            next_history = (stored_sha, *prev_shas)
            await _SKILL_STORE.update_fields(
                session,
                skill.id,
                title=title,
                description=desc,
                content=new_canonical,
                files=new_files,
                imported_content_sha256=new_bundle_sha,
                template_content_sha256=format_template_sha(
                    template_revision, new_template_sha, next_history
                ),
                template_update_available=False,
                update_template_fields=True,
            )
            agents = await _SKILL_STORE.list_skill_agents(session, skill.id)
            affected_agent_ids.extend(a.id for a in agents)
            changed_count += 1
        elif not skill.template_update_available:
            await _SKILL_STORE.update_fields(
                session,
                skill.id,
                template_update_available=True,
                update_template_fields=True,
            )
            changed_count += 1

    unique_agents = list(dict.fromkeys(affected_agent_ids))
    revisions = (
        await notify_agent_skills_changed(session, unique_agents)
        if unique_agents
        else {}
    )
    return changed_count, unique_agents, revisions

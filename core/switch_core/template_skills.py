"""Library skill resolution, preview, import, Trust checking, and updates for templates."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace as dc_replace
from typing import TYPE_CHECKING, Any, Literal

import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Skill, Template
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.skill_store import SkillBundle, SkillStore
from switch_core.official_templates import is_official, official_template
from switch_core.skill_validation import (
    MAX_SKILLS,
    RESERVED_SKILL_NAMES,
    SKILL_NAME_RE,
    extract_frontmatter_description,
    render_skill_markdown,
    skill_bundle_sha256,
    skill_trust_content_sha256,
    validate_skill_content,
    validate_skill_description,
    validate_skill_files,
    validate_skill_name,
    validate_skill_total_bytes,
)
from switch_core.skills_notify import notify_agent_skills_changed, nudge_after_commit
from switch_core.template_yaml import load_template_yaml
from switch_core.trust.client import TrustClient
from switch_core.trust.skills import SkillTrustVerdict, check_skill_trust

if TYPE_CHECKING:
    from switch_core.template_runs import NewAgentPlan

BUDDY_TEMPLATE_ID = "official:switch-buddy"
SYSTEM_SKILL_NAMES: frozenset[str] = frozenset({"switch"})

SkillResolutionChoice = Literal["rename", "use_existing"]
SkillPreviewStatus = Literal["new", "clash", "reused", "built_in", "not_found"]


class TemplateSkillError(ValueError):
    """Raised when a template's skill cannot be validated, found, or passed by Trust."""

    def __init__(self, code: str, message: str, *, slug: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.slug = slug


@dataclass(frozen=True, slots=True)
class TemplateSkillSpec:
    """One skill declared on an agent in a template: either a short name or an inline bundle."""

    kind: Literal["named", "inline"]
    name: str
    content: str | None = None
    title: str | None = None
    description: str | None = None
    files: tuple[tuple[str, str], ...] = ()
    legacy_no_description: bool = False

    @property
    def files_dict(self) -> dict[str, str]:
        return dict(self.files)


def _slugify_template(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "template").lower()).strip("-")
    return cleaned[:24] or "template"


def _suggest_clash_slug(
    base_slug: str, template_slug: str, taken_slugs: set[str]
) -> str:
    suffix = f"-{_slugify_template(template_slug)}"
    trimmed = base_slug[: max(1, 64 - len(suffix))].rstrip("-_") or "skill"
    candidate = f"{trimmed}{suffix}"
    if candidate not in taken_slugs and SKILL_NAME_RE.match(candidate):
        return candidate
    for idx in range(2, 1000):
        num_suffix = f"{suffix}-{idx}"
        trimmed = base_slug[: max(1, 64 - len(num_suffix))].rstrip("-_") or "skill"
        candidate = f"{trimmed}{num_suffix}"
        if candidate not in taken_slugs and SKILL_NAME_RE.match(candidate):
            return candidate
    raise TemplateSkillError(
        "skill_clash_exhausted",
        f"Could not find a free name for skill '{base_slug}'.",
        slug=base_slug,
    )


@dataclass(frozen=True)
class UpdatedSkillSnapshot:
    """Pre-update snapshot of a Library skill updated in place during a template run."""

    skill_id: str
    title: str
    description: str
    content: str
    files: tuple[tuple[str, str], ...]
    imported_content_sha256: str | None
    template_content_sha256: str | None
    trust_status: str | None
    trust_note: str | None
    trust_checked_sha256: str | None


@dataclass(frozen=True)
class MaterializedTemplateSkills:
    """Result of materializing Library skills for a template run."""

    attached_by_slot: dict[str, list[str]]
    created_skill_ids: tuple[str, ...] = ()
    updated_skill_ids: tuple[str, ...] = ()
    updated_snapshots: tuple[UpdatedSkillSnapshot, ...] = ()


async def undo_materialized_template_skills(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    created_skill_ids: tuple[str, ...] | list[str],
    updated_snapshots: tuple[UpdatedSkillSnapshot, ...]
    | list[UpdatedSkillSnapshot] = (),
    *,
    store: SkillStore | None = None,
) -> None:
    """Delete Library skills newly imported by an undone run and revert any in-place updates."""
    if not created_skill_ids and not updated_snapshots:
        return
    skill_store = store or SkillStore()
    async with tenant_session(session_factory, tenant_id) as session:
        for skill_id in created_skill_ids:
            await skill_store.delete(session, skill_id)
        notify_ids: set[str] = set()
        for snap in updated_snapshots:
            await skill_store.update_fields(
                session,
                snap.skill_id,
                title=snap.title,
                description=snap.description,
                content=snap.content,
                files=dict(snap.files),
                imported_content_sha256=snap.imported_content_sha256,
                template_content_sha256=snap.template_content_sha256,
                trust_status=snap.trust_status,
                trust_note=snap.trust_note,
                trust_checked_sha256=snap.trust_checked_sha256,
            )
            for att in await skill_store.list_skill_agents(session, snap.skill_id):
                notify_ids.add(att.id)
        revisions = (
            await notify_agent_skills_changed(session, sorted(notify_ids))
            if notify_ids
            else {}
        )
        await session.commit()
        if revisions:
            nudge_after_commit(revisions)


_FM_BLOCK_RE = re.compile(
    r"\A(\ufeff?---\r?\n)(.*?)(\r?\n---(?:\r?\n|\Z))(.*)\Z", re.DOTALL
)


def _normalize_legacy_frontmatter(raw_content: str) -> str:
    """Quote unquoted `description:` values containing `: ` when YAML parsing fails.

    Preserves strict YAML validation for genuinely malformed frontmatter while
    allowing legacy Switch skills (such as a modified Buddy document) whose
    single-line `description:` contains an unquoted colon.
    """
    match = _FM_BLOCK_RE.match(raw_content)
    if not match:
        return raw_content
    raw_header = match.group(2)
    try:
        yaml.safe_load(raw_header)
        return raw_content
    except yaml.YAMLError:
        pass
    fixed_lines: list[str] = []
    changed = False
    for line in raw_header.splitlines():
        if line.startswith("description:"):
            val = line[len("description:") :].strip()
            if (
                val
                and not (
                    (val.startswith('"') and val.endswith('"'))
                    or (val.startswith("'") and val.endswith("'"))
                )
                and ": " in val
            ):
                escaped = val.replace("\\", "\\\\").replace('"', '\\"')
                fixed_lines.append(f'description: "{escaped}"')
                changed = True
                continue
        fixed_lines.append(line)
    if not changed:
        return raw_content
    candidate_header = "\n".join(fixed_lines)
    try:
        parsed = yaml.safe_load(candidate_header)
    except yaml.YAMLError:
        return raw_content
    if not isinstance(parsed, dict):
        return raw_content
    return f"{match.group(1)}{candidate_header}{match.group(3)}{match.group(4)}"


_LIST_PREFIX_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)")
_HR_RE = re.compile(r"^(?:---+|\*\*\*+|___+)$")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")
_PLACEHOLDER_SPLIT_RE = re.compile(r"\{[^{}]+\}")


def _derive_legacy_description(content: str, fallback_name: str) -> str:
    """Derive a plain description from the first plain line of a legacy
    `{name, content}` skill, falling back to the skill's name."""
    body = content
    fm = _FM_BLOCK_RE.match(content)
    if fm:
        body = fm.group(4)
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or _HR_RE.match(line):
            continue
        line = line.lstrip("#>").strip()
        line = _LIST_PREFIX_RE.sub("", line).strip()
        if line:
            return line[:1024]
    return fallback_name[:1024]


def _strict_validate_inline_spec(spec: TemplateSkillSpec) -> TemplateSkillSpec:
    """Validate an inline TemplateSkillSpec strictly for Library import."""
    has_desc = spec.description is not None and bool(spec.description.strip())
    raw_item: dict[str, Any] = {
        "name": spec.name,
        "content": spec.content or "",
    }
    if not (spec.legacy_no_description and not has_desc):
        if spec.title is not None:
            raw_item["title"] = spec.title
        if has_desc:
            raw_item["description"] = spec.description
        if spec.files:
            raw_item["files"] = spec.files_dict
    try:
        return parse_agent_skills([raw_item], strict_inline=True)[0]
    except (TemplateSkillError, ValueError) as exc:
        raise TemplateSkillError("invalid_skills", str(exc), slug=spec.name) from exc


def validate_template_skills_for_save(document: str) -> None:
    """Validate skill declarations when saving a v2 template so invalid names or
    inline skills fail at save time rather than only at preview/run."""
    agent_skills = extract_template_agent_skills(document)
    for _, _, specs in agent_skills:
        for spec in specs:
            if spec.kind == "inline":
                _strict_validate_inline_spec(spec)


def _validate_named_skill(raw: str) -> str:
    slug = raw.strip()
    if slug in SYSTEM_SKILL_NAMES:
        return slug
    return validate_skill_name(slug)


def parse_agent_skills(
    raw_skills: Any,
    *,
    allow_reserved_inline: bool = False,
    strict_inline: bool = True,
) -> list[TemplateSkillSpec]:
    """Parse an agent's `skills:` list into `TemplateSkillSpec` items.

    Accepts short-name strings (`"release-checklist"`) and inline objects
    (`{ name, content, title?, description?, files? }`). Validates inline
    skills against strict allowlist, path, frontmatter, and size rules.
    """
    if raw_skills is None:
        return []
    if not isinstance(raw_skills, list):
        raise TemplateSkillError("invalid_skills", "skills must be a list.")
    specs: list[TemplateSkillSpec] = []
    seen: set[str] = set()
    for item in raw_skills:
        if isinstance(item, str):
            slug = _validate_named_skill(item)
            if slug in seen:
                continue
            seen.add(slug)
            specs.append(TemplateSkillSpec(kind="named", name=slug))
            continue
        if not isinstance(item, dict):
            raise TemplateSkillError(
                "invalid_skills",
                "each skill must be a skill name string or a mapping with name and content.",
            )
        raw_name = item.get("name")
        raw_content = item.get("content")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise TemplateSkillError(
                "invalid_skills", "each inline skill must have a string name."
            )
        if not isinstance(raw_content, str):
            raise TemplateSkillError(
                "invalid_skills",
                f"inline skill {raw_name!r} must have string content.",
            )
        slug = raw_name.strip()
        if allow_reserved_inline and slug in RESERVED_SKILL_NAMES:
            pass
        else:
            slug = validate_skill_name(slug)
        if slug in seen:
            continue
        seen.add(slug)
        raw_title = item.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            raise TemplateSkillError(
                "invalid_skills", f"skill {slug!r} title must be a string."
            )
        raw_desc = item.get("description")
        if raw_desc is not None and not isinstance(raw_desc, str):
            raise TemplateSkillError(
                "invalid_skills", f"skill {slug!r} description must be a string."
            )
        raw_files = item.get("files")
        if raw_files is not None and (
            not isinstance(raw_files, dict)
            or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in raw_files.items()
            )
        ):
            raise TemplateSkillError(
                "invalid_skills",
                f"skill {slug!r} files must be a mapping of relative path to text content.",
            )
        is_legacy_shape = set(item.keys()) <= {"name", "content"}
        desc: str | None
        if strict_inline:
            normalized_content = _normalize_legacy_frontmatter(raw_content)
            candidate_desc = (
                raw_desc.strip()
                if raw_desc is not None and raw_desc.strip()
                else extract_frontmatter_description(normalized_content)
            )
            desc = validate_skill_description(candidate_desc)
            if not desc:
                if is_legacy_shape:
                    desc = validate_skill_description(
                        _derive_legacy_description(normalized_content, slug)
                    )
                else:
                    raise TemplateSkillError(
                        "invalid_skills",
                        f"Inline skill {slug!r} must include a description (in the template spec or SKILL.md frontmatter).",
                        slug=slug,
                    )
            validate_skill_content(normalized_content)
            canonical = render_skill_markdown(
                slug,
                desc,
                normalized_content,
                fallback_to_frontmatter=True,
            )
            validate_skill_content(canonical)
            validated_files = (
                validate_skill_files(raw_files, strict=True) or {}
                if raw_files is not None
                else {}
            )
            validate_skill_total_bytes(canonical, validated_files)
        else:
            desc = (raw_desc.strip() or None) if raw_desc is not None else None
            canonical = raw_content
            validated_files = dict(raw_files) if raw_files is not None else {}
        title = (raw_title.strip() or slug) if raw_title is not None else slug
        specs.append(
            TemplateSkillSpec(
                kind="inline",
                name=slug,
                content=canonical,
                title=title,
                description=desc,
                files=tuple(sorted(validated_files.items())),
                legacy_no_description=is_legacy_shape and raw_desc is None,
            )
        )
    return specs


def extract_template_agent_skills(
    document: str, *, allow_reserved_inline: bool = False
) -> list[tuple[str, str, list[TemplateSkillSpec]]]:
    """Extract `(slot, display_name, specs)` for every agent declaring `skills:` in YAML."""
    data = load_template_yaml(document)
    if not isinstance(data, dict):
        return []
    agents: list[tuple[str, dict[str, Any]]] = []
    resources = data.get("resources")
    if isinstance(resources, dict):
        for key, spec in resources.items():
            if isinstance(spec, dict) and spec.get("type") == "agent":
                agents.append((str(key), spec))
    elif isinstance(data.get("agent"), dict):
        agents.append(("agent", data["agent"]))
    elif isinstance(data.get("agents"), list):
        for idx, spec in enumerate(data["agents"]):
            if isinstance(spec, dict):
                slot = str(spec.get("name") or f"agent-{idx + 1}")
                agents.append((slot, spec))
    out: list[tuple[str, str, list[TemplateSkillSpec]]] = []
    for slot, spec in agents:
        raw_skills = spec.get("skills")
        if not raw_skills:
            continue
        parsed = parse_agent_skills(
            raw_skills,
            allow_reserved_inline=allow_reserved_inline,
            strict_inline=not allow_reserved_inline,
        )
        if parsed:
            label = str(spec.get("display_name") or spec.get("name") or slot)
            out.append((slot, label, parsed))
    return out


def _render_name_placeholders(raw_name: str, inputs: dict[str, Any] | None) -> str:
    if not inputs or "{" not in raw_name:
        return raw_name

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        val = inputs.get(key)
        return str(val) if val is not None and str(val) != "" else match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, raw_name)


def _matches_literal_segments(rendered_name: str, candidate: str) -> bool:
    """Linear, non-backtracking match on the literal text either side of each
    `{placeholder}` in `rendered_name`.

    Requires at least one non-empty literal segment (a bare `{param}` with no
    surrounding literals never matches here, so the server never guesses).
    """
    if "{" not in rendered_name or "}" not in rendered_name:
        return False
    literals = _PLACEHOLDER_SPLIT_RE.split(rendered_name)
    if len(literals) < 2 or not any(literals):
        return False
    first, last = literals[0], literals[-1]
    if first and not candidate.startswith(first):
        return False
    if last and not candidate.endswith(last):
        return False
    pos = len(first)
    end = len(candidate) - len(last) if last else len(candidate)
    if end < pos:
        return False
    for middle in literals[1:-1]:
        # Each placeholder before a middle segment must match at least 1 char.
        pos += 1
        if pos > end:
            return False
        if middle:
            found = candidate.find(middle, pos, end)
            if found == -1:
                return False
            pos = found + len(middle)
    # Final placeholder before `last` must match at least 1 char.
    return pos + 1 <= end


@dataclass(frozen=True, slots=True)
class _TemplateAgentSlotEntry:
    raw_slot: str
    raw_name: str
    rendered_name: str
    is_singular: bool
    allow_existing: bool
    specs: tuple[TemplateSkillSpec, ...]


def match_template_skills_to_plans(
    document: str,
    plans: Sequence[NewAgentPlan],
    *,
    inputs: dict[str, Any] | None = None,
    allow_reserved_inline: bool = False,
) -> list[NewAgentPlan]:
    """Attach template-declared skills to resolved `POST /rooms/from-template` plans.

    1. Matches on the template's exact slot key (`skill_plan[].slot`) or rendered
       agent name — independent of plan order or `inputs`.
    2. For older Consoles that send the resolved agent name instead of the slot
       key, falls back to a linear non-backtracking match on the literal text
       either side of each placeholder, refusing with 422 if more than one plan
       or more than one template agent fits.
    3. Skips unclaimed `allow_existing` agents (filled by an existing agent);
       refuses any other unclaimed template agent that declares `skills:`.
    """
    data = load_template_yaml(document)
    if not isinstance(data, dict):
        return list(plans)

    entries: list[_TemplateAgentSlotEntry] = []
    resources = data.get("resources")
    if isinstance(resources, dict):
        for key, spec in resources.items():
            if not (isinstance(spec, dict) and spec.get("type") == "agent"):
                continue
            raw_skills = spec.get("skills")
            parsed = (
                parse_agent_skills(
                    raw_skills,
                    allow_reserved_inline=allow_reserved_inline,
                    strict_inline=not allow_reserved_inline,
                )
                if raw_skills
                else []
            )
            raw_name = str(spec.get("name") or key)
            entries.append(
                _TemplateAgentSlotEntry(
                    raw_slot=str(key),
                    raw_name=raw_name,
                    rendered_name=_render_name_placeholders(raw_name, inputs),
                    is_singular=False,
                    allow_existing=bool(spec.get("allow_existing")),
                    specs=tuple(parsed),
                )
            )
    elif isinstance(data.get("agent"), dict):
        spec = data["agent"]
        raw_skills = spec.get("skills")
        parsed = (
            parse_agent_skills(
                raw_skills,
                allow_reserved_inline=allow_reserved_inline,
                strict_inline=not allow_reserved_inline,
            )
            if raw_skills
            else []
        )
        raw_name = str(spec.get("name") or "agent")
        entries.append(
            _TemplateAgentSlotEntry(
                raw_slot="agent",
                raw_name=raw_name,
                rendered_name=_render_name_placeholders(raw_name, inputs),
                is_singular=True,
                allow_existing=bool(spec.get("allow_existing")),
                specs=tuple(parsed),
            )
        )
    elif isinstance(data.get("agents"), list):
        for idx, spec in enumerate(data["agents"]):
            if not isinstance(spec, dict):
                continue
            raw_skills = spec.get("skills")
            parsed = (
                parse_agent_skills(
                    raw_skills,
                    allow_reserved_inline=allow_reserved_inline,
                    strict_inline=not allow_reserved_inline,
                )
                if raw_skills
                else []
            )
            raw_name = str(spec.get("name") or f"agent-{idx + 1}")
            entries.append(
                _TemplateAgentSlotEntry(
                    raw_slot=raw_name,
                    raw_name=raw_name,
                    rendered_name=_render_name_placeholders(raw_name, inputs),
                    is_singular=False,
                    allow_existing=bool(spec.get("allow_existing")),
                    specs=tuple(parsed),
                )
            )

    if not any(entry.specs for entry in entries):
        return list(plans)

    matched_entry_to_plan: dict[int, int] = {}
    matched_plan_to_entry: dict[int, int] = {}

    # Pass 1: Exact match on template slot key (or rendered name, or singular `agent:`).
    if len(entries) == 1 and entries[0].is_singular and len(plans) == 1:
        matched_entry_to_plan[0] = 0
        matched_plan_to_entry[0] = 0
    else:
        exact_by_entry: dict[int, list[int]] = {}
        exact_by_plan: dict[int, list[int]] = {}
        for e_idx, entry in enumerate(entries):
            for p_idx, plan in enumerate(plans):
                if (
                    plan.slot == entry.raw_slot
                    or plan.slot == entry.rendered_name
                    or plan.name == entry.rendered_name
                ):
                    exact_by_entry.setdefault(e_idx, []).append(p_idx)
                    exact_by_plan.setdefault(p_idx, []).append(e_idx)
        for e_idx, p_list in exact_by_entry.items():
            if len(p_list) > 1 and entries[e_idx].specs:
                raise TemplateSkillError(
                    "ambiguous_template_skills",
                    f"Template skills for agent '{entries[e_idx].rendered_name}' matched more than one agent in this run.",
                )
        for p_idx, e_list in exact_by_plan.items():
            if len(e_list) > 1 and any(entries[e].specs for e in e_list):
                raise TemplateSkillError(
                    "ambiguous_template_skills",
                    f"Agent '{plans[p_idx].name}' matched more than one template agent with skills.",
                )
        for e_idx, p_list in exact_by_entry.items():
            if len(p_list) == 1 and len(exact_by_plan[p_list[0]]) == 1:
                p_idx = p_list[0]
                matched_entry_to_plan[e_idx] = p_idx
                matched_plan_to_entry[p_idx] = e_idx

    # Pass 2: Linear non-backtracking literal fallback for older Consoles.
    remaining_entries = [
        e_idx for e_idx in range(len(entries)) if e_idx not in matched_entry_to_plan
    ]
    remaining_plans = [
        p_idx for p_idx in range(len(plans)) if p_idx not in matched_plan_to_entry
    ]
    if remaining_entries and remaining_plans:
        lit_by_entry: dict[int, list[int]] = {}
        lit_by_plan: dict[int, list[int]] = {}
        for e_idx in remaining_entries:
            entry = entries[e_idx]
            for p_idx in remaining_plans:
                plan = plans[p_idx]
                if _matches_literal_segments(
                    entry.rendered_name, plan.name
                ) or _matches_literal_segments(entry.rendered_name, plan.slot):
                    lit_by_entry.setdefault(e_idx, []).append(p_idx)
                    lit_by_plan.setdefault(p_idx, []).append(e_idx)
        for e_idx, p_list in lit_by_entry.items():
            if len(p_list) > 1 and entries[e_idx].specs:
                raise TemplateSkillError(
                    "ambiguous_template_skills",
                    f"Template skills for agent '{entries[e_idx].rendered_name}' matched more than one agent in this run.",
                )
        for p_idx, e_list in lit_by_plan.items():
            if len(e_list) > 1 and any(entries[e].specs for e in e_list):
                raise TemplateSkillError(
                    "ambiguous_template_skills",
                    f"Agent '{plans[p_idx].name}' matched more than one template agent with skills.",
                )
        for e_idx, p_list in lit_by_entry.items():
            if len(p_list) == 1 and len(lit_by_plan[p_list[0]]) == 1:
                p_idx = p_list[0]
                matched_entry_to_plan[e_idx] = p_idx
                matched_plan_to_entry[p_idx] = e_idx

    # Pass 3: Refuse unclaimed skills unless the template agent has `allow_existing`.
    matched_by_plan: dict[int, tuple[TemplateSkillSpec, ...]] = {}
    for e_idx, entry in enumerate(entries):
        if not entry.specs:
            continue
        if e_idx in matched_entry_to_plan:
            matched_by_plan[matched_entry_to_plan[e_idx]] = entry.specs
        elif not entry.allow_existing:
            raise TemplateSkillError(
                "unmatched_template_skills",
                f"Template skills for agent '{entry.rendered_name}' could not be matched to any agent in this run.",
            )

    return [
        dc_replace(plan, library_skills=matched_by_plan[idx])
        if not plan.library_skills and idx in matched_by_plan
        else plan
        for idx, plan in enumerate(plans)
    ]


async def _find_identical_renamed_copy(
    session: AsyncSession,
    skill_store: SkillStore,
    owner_skills: list[Skill],
    spec: TemplateSkillSpec,
) -> Skill | None:
    """Find an earlier template-renamed copy (e.g. `<slug>-<tpl>`) with identical content."""
    prefix = f"{spec.name}-"
    for candidate in owner_skills:
        if candidate.slug == spec.name:
            continue
        if candidate.template_skill_key != spec.name and not candidate.slug.startswith(
            prefix
        ):
            continue
        candidate_bundle = await skill_store.get_bundle(session, candidate.id)
        if candidate_bundle is None:
            continue
        expected_content = render_skill_markdown(
            candidate.slug,
            spec.description or "",
            spec.content or "",
            fallback_to_frontmatter=False,
        )
        if skill_bundle_sha256(
            candidate_bundle.content, candidate_bundle.files
        ) == skill_bundle_sha256(expected_content, spec.files_dict):
            return candidate
    return None


async def preview_template_skills(
    session: AsyncSession,
    *,
    owner_id: str,
    template_id: str | None,
    template_slug: str,
    agent_skills: list[tuple[str, str, list[TemplateSkillSpec]]],
    store: SkillStore | None = None,
) -> list[dict[str, Any]]:
    """Compute the per-agent skill preview plan (new / clash / reused / built_in / not_found)."""
    skill_store = store or SkillStore()
    owner_skills = await skill_store.list_for_user(session, owner_id)
    by_slug = {s.slug: s for s in owner_skills}
    by_template_key: dict[str, Skill] = (
        {
            s.template_skill_key: s
            for s in owner_skills
            if s.template_id == template_id and s.template_skill_key
        }
        if template_id
        else {}
    )
    taken_slugs = set(by_slug.keys())
    planned_inline_slugs: dict[
        str, tuple[SkillPreviewStatus, str | None, str | None, bool, bool]
    ] = {}

    panels: list[dict[str, Any]] = []
    for slot, agent_name, specs in agent_skills:
        rows: list[dict[str, Any]] = []
        for spec in specs:
            if template_id == BUDDY_TEMPLATE_ID:
                rows.append(
                    {
                        "name": spec.name,
                        "kind": spec.kind,
                        "status": "built_in",
                        "suggested_slug": None,
                        "existing_skill_id": None,
                    }
                )
                continue

            if spec.kind == "named":
                if spec.name in SYSTEM_SKILL_NAMES:
                    rows.append(
                        {
                            "name": spec.name,
                            "kind": "named",
                            "status": "built_in",
                            "suggested_slug": None,
                            "existing_skill_id": None,
                            "reused_from_template": False,
                        }
                    )
                elif spec.name in by_slug:
                    existing_named = by_slug[spec.name]
                    rows.append(
                        {
                            "name": spec.name,
                            "kind": "named",
                            "status": "reused",
                            "suggested_slug": None,
                            "existing_skill_id": existing_named.id,
                            "reused_from_template": bool(
                                template_id is not None
                                and existing_named.template_id == template_id
                            ),
                        }
                    )
                else:
                    rows.append(
                        {
                            "name": spec.name,
                            "kind": "named",
                            "status": "not_found",
                            "suggested_slug": None,
                            "existing_skill_id": None,
                            "reused_from_template": False,
                        }
                    )
                continue

            # Validate inline skills strictly before importing into Library.
            spec = _strict_validate_inline_spec(spec)
            # Inline skill
            reused_from_tpl = False
            will_update = False
            if spec.name in planned_inline_slugs:
                status, suggested, existing_id, reused_from_tpl, will_update = (
                    planned_inline_slugs[spec.name]
                )
            elif spec.name in by_template_key:
                existing = by_template_key[spec.name]
                existing_bundle = await skill_store.get_bundle(session, existing.id)
                if existing_bundle is not None:
                    next_content = render_skill_markdown(
                        existing.slug,
                        spec.description or "",
                        spec.content or "",
                        fallback_to_frontmatter=False,
                    )
                    new_sha = skill_bundle_sha256(next_content, spec.files_dict)
                    current_sha = skill_bundle_sha256(
                        existing_bundle.content, existing_bundle.files
                    )
                    if (
                        existing.template_content_sha256 != new_sha
                        and current_sha != new_sha
                        and (
                            existing.template_content_sha256 is None
                            or current_sha == existing.template_content_sha256
                        )
                    ):
                        will_update = True
                status, suggested, existing_id, reused_from_tpl = (
                    "reused",
                    None,
                    existing.id,
                    not will_update,
                )
            elif spec.name in by_slug:
                existing = by_slug[spec.name]
                existing_bundle = await skill_store.get_bundle(session, existing.id)
                spec_sha = skill_bundle_sha256(spec.content or "", spec.files_dict)
                existing_sha = (
                    skill_bundle_sha256(existing_bundle.content, existing_bundle.files)
                    if existing_bundle is not None
                    else None
                )
                if existing_sha == spec_sha:
                    status, suggested, existing_id, reused_from_tpl = (
                        "reused",
                        None,
                        existing.id,
                        bool(
                            template_id is not None
                            and existing.template_id == template_id
                        ),
                    )
                else:
                    # Check if an earlier template-renamed copy (e.g. `<slug>-<tpl>`)
                    # already exists with identical content.
                    identical_copy = await _find_identical_renamed_copy(
                        session, skill_store, owner_skills, spec
                    )
                    if identical_copy is not None:
                        status, suggested, existing_id, reused_from_tpl = (
                            "reused",
                            None,
                            identical_copy.id,
                            False,
                        )
                    else:
                        suggested_slug = _suggest_clash_slug(
                            spec.name, template_slug, taken_slugs
                        )
                        taken_slugs.add(suggested_slug)
                        status, suggested, existing_id, reused_from_tpl = (
                            "clash",
                            suggested_slug,
                            existing.id,
                            False,
                        )
            else:
                taken_slugs.add(spec.name)
                status, suggested, existing_id, reused_from_tpl = (
                    "new",
                    None,
                    None,
                    False,
                )

            planned_inline_slugs[spec.name] = (
                status,
                suggested,
                existing_id,
                reused_from_tpl,
                will_update,
            )
            rows.append(
                {
                    "name": spec.name,
                    "kind": "inline",
                    "status": status,
                    "suggested_slug": suggested,
                    "existing_skill_id": existing_id,
                    "reused_from_template": reused_from_tpl,
                    "will_update": will_update,
                }
            )
        if rows:
            panels.append({"slot": slot, "agent_name": agent_name, "skills": rows})
    return panels


async def materialize_template_skills(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    trust_client: TrustClient,
    *,
    tenant_id: str,
    owner_id: str,
    template_id: str | None,
    template_slug: str,
    is_official: bool,
    agent_skills_by_slot: dict[str, list[TemplateSkillSpec]],
    skill_resolutions: dict[str, SkillResolutionChoice] | None = None,
    store: SkillStore | None = None,
) -> MaterializedTemplateSkills:
    """Validate, Trust-check, import/reuse Library skills for a template run.

    Runs BEFORE any agents or rooms are created. Returns
    `MaterializedTemplateSkills(attached_by_slot, created_skill_ids)`.
    """
    if template_id == BUDDY_TEMPLATE_ID or not agent_skills_by_slot:
        return MaterializedTemplateSkills(attached_by_slot={}, created_skill_ids=())

    resolutions = skill_resolutions or {}
    skill_store = store or SkillStore()
    owner_skills = await skill_store.list_for_user(session, owner_id)
    by_slug = {s.slug: s for s in owner_skills}
    by_template_key: dict[str, Skill] = (
        {
            s.template_skill_key: s
            for s in owner_skills
            if s.template_id == template_id and s.template_skill_key
        }
        if template_id
        else {}
    )
    taken_slugs = set(by_slug.keys())

    # 1. Pre-check all named skills, 16-skill cap, built-in clashes, and collect inline skills to import or update.
    inline_to_import: dict[str, tuple[TemplateSkillSpec, str]] = {}
    inline_to_update: dict[str, tuple[Skill, TemplateSkillSpec]] = {}
    reused_identical_by_key: dict[str, Skill] = {}
    for slot, specs in agent_skills_by_slot.items():
        built_in_names: set[str] = set()
        slot_library_slugs: set[str] = set()
        for spec in specs:
            if spec.kind == "named":
                if spec.name in SYSTEM_SKILL_NAMES:
                    built_in_names.add(spec.name)
                    continue
                if spec.name not in by_slug:
                    raise TemplateSkillError(
                        "skill_not_found",
                        f"{spec.name} isn't in your Library.",
                        slug=spec.name,
                    )
                slot_library_slugs.add(spec.name)
                continue
            # Validate inline skills strictly before importing into Library.
            spec = _strict_validate_inline_spec(spec)
            # Inline skill
            if spec.name in by_template_key:
                existing = by_template_key[spec.name]
                slot_library_slugs.add(existing.slug)
                if spec.name not in inline_to_update:
                    existing_bundle = await skill_store.get_bundle(session, existing.id)
                    if existing_bundle is not None:
                        next_content = render_skill_markdown(
                            existing.slug,
                            spec.description or "",
                            spec.content or "",
                            fallback_to_frontmatter=False,
                        )
                        new_sha = skill_bundle_sha256(next_content, spec.files_dict)
                        current_sha = skill_bundle_sha256(
                            existing_bundle.content, existing_bundle.files
                        )
                        if (
                            existing.template_content_sha256 != new_sha
                            and current_sha != new_sha
                            and (
                                existing.template_content_sha256 is None
                                or current_sha == existing.template_content_sha256
                            )
                        ):
                            inline_to_update[spec.name] = (existing, spec)
                continue
            if spec.name in inline_to_import:
                slot_library_slugs.add(inline_to_import[spec.name][1])
                continue
            if spec.name in reused_identical_by_key:
                slot_library_slugs.add(reused_identical_by_key[spec.name].slug)
                continue
            if spec.name in by_slug:
                existing = by_slug[spec.name]
                existing_bundle = await skill_store.get_bundle(session, existing.id)
                spec_sha = skill_bundle_sha256(spec.content or "", spec.files_dict)
                existing_sha = (
                    skill_bundle_sha256(existing_bundle.content, existing_bundle.files)
                    if existing_bundle is not None
                    else None
                )
                if existing_sha == spec_sha:
                    reused_identical_by_key[spec.name] = existing
                    slot_library_slugs.add(existing.slug)
                    continue
                identical_copy = await _find_identical_renamed_copy(
                    session, skill_store, owner_skills, spec
                )
                if (
                    identical_copy is not None
                    and resolutions.get(spec.name) != "use_existing"
                ):
                    reused_identical_by_key[spec.name] = identical_copy
                    slot_library_slugs.add(identical_copy.slug)
                    continue
                choice = resolutions.get(spec.name, "rename")
                if choice == "use_existing":
                    slot_library_slugs.add(existing.slug)
                    continue
                final_slug = _suggest_clash_slug(spec.name, template_slug, taken_slugs)
                taken_slugs.add(final_slug)
                inline_to_import[spec.name] = (spec, final_slug)
                slot_library_slugs.add(final_slug)
            else:
                taken_slugs.add(spec.name)
                inline_to_import[spec.name] = (spec, spec.name)
                slot_library_slugs.add(spec.name)

        if len(built_in_names | slot_library_slugs) > MAX_SKILLS:
            raise TemplateSkillError(
                "too_many_skills",
                f"An agent can have at most {MAX_SKILLS} skills total (including built-in template skills).",
            )

    # 2. Run chunked Switch Trust on every new or updated inline skill from non-official templates BEFORE writing anything.
    verdicts: dict[str, tuple[str, SkillTrustVerdict]] = {}
    for raw_key, (spec, final_slug) in inline_to_import.items():
        new_id = str(uuid.uuid4())
        canonical_content = spec.content or ""
        if final_slug != spec.name:
            canonical_content = render_skill_markdown(
                final_slug,
                spec.description or "",
                canonical_content,
                fallback_to_frontmatter=False,
            )
        if is_official:
            verdict = SkillTrustVerdict(status=None, note=None, blocked=False)
        else:
            verdict = await check_skill_trust(
                trust_client,
                session_factory,
                tenant_id=tenant_id,
                target_id=new_id,
                slug=final_slug,
                title=spec.title or final_slug,
                description=spec.description or "",
                content=canonical_content,
                files=spec.files_dict,
            )
            if verdict.blocked:
                raise TemplateSkillError(
                    "trust_blocked",
                    f"Switch Trust stopped the skill {spec.name} in this template, so nothing was created.",
                    slug=spec.name,
                )
        verdicts[raw_key] = (new_id, verdict)

    update_verdicts: dict[str, SkillTrustVerdict] = {}
    for raw_key, (existing, spec) in inline_to_update.items():
        next_content = render_skill_markdown(
            existing.slug,
            spec.description or "",
            spec.content or "",
            fallback_to_frontmatter=False,
        )
        if is_official:
            verdict = SkillTrustVerdict(status=None, note=None, blocked=False)
        else:
            verdict = await check_skill_trust(
                trust_client,
                session_factory,
                tenant_id=tenant_id,
                target_id=existing.id,
                slug=existing.slug,
                title=spec.title or existing.title,
                description=spec.description or "",
                content=next_content,
                files=spec.files_dict,
            )
            if verdict.blocked:
                raise TemplateSkillError(
                    "trust_blocked",
                    f"Switch Trust stopped the skill {spec.name} in this template, so nothing was created.",
                    slug=spec.name,
                )
        update_verdicts[raw_key] = verdict

    # 3. Create new Library skills, update unedited template copies, and map each agent slot to its skill IDs.
    imported_by_key: dict[str, Skill] = {}
    created_skill_ids: list[str] = []
    updated_skill_ids: list[str] = []
    updated_snapshots: list[UpdatedSkillSnapshot] = []
    for raw_key, (existing, spec) in inline_to_update.items():
        verdict = update_verdicts[raw_key]
        prev_bundle = await skill_store.get_bundle(session, existing.id)
        if prev_bundle is not None:
            updated_snapshots.append(
                UpdatedSkillSnapshot(
                    skill_id=existing.id,
                    title=existing.title,
                    description=existing.description,
                    content=prev_bundle.content,
                    files=tuple(sorted(prev_bundle.files.items())),
                    imported_content_sha256=existing.imported_content_sha256,
                    template_content_sha256=existing.template_content_sha256,
                    trust_status=existing.trust_status,
                    trust_note=existing.trust_note,
                    trust_checked_sha256=existing.trust_checked_sha256,
                )
            )
        next_content = render_skill_markdown(
            existing.slug,
            spec.description or "",
            spec.content or "",
            fallback_to_frontmatter=False,
        )
        files_map = spec.files_dict
        new_sha = skill_bundle_sha256(next_content, files_map)
        trust_checked_sha = (
            skill_trust_content_sha256(
                slug=existing.slug,
                title=spec.title or existing.title,
                description=spec.description or "",
                bundle_sha256=new_sha,
            )
            if verdict.status is not None
            else None
        )
        await skill_store.update_fields(
            session,
            existing.id,
            title=spec.title or existing.title,
            description=spec.description or "",
            content=next_content,
            files=files_map,
            imported_content_sha256=new_sha,
            template_content_sha256=new_sha,
            trust_status=verdict.status,
            trust_note=verdict.note,
            trust_checked_sha256=trust_checked_sha,
        )
        updated_skill_ids.append(existing.id)
    for raw_key, (spec, final_slug) in inline_to_import.items():
        new_id, verdict = verdicts[raw_key]
        canonical_content = spec.content or ""
        if final_slug != spec.name:
            canonical_content = render_skill_markdown(
                final_slug,
                spec.description or "",
                canonical_content,
                fallback_to_frontmatter=False,
            )
        files_map = spec.files_dict
        bundle_sha = skill_bundle_sha256(canonical_content, files_map)
        trust_checked_sha = (
            skill_trust_content_sha256(
                slug=final_slug,
                title=spec.title or final_slug,
                description=spec.description or "",
                bundle_sha256=bundle_sha,
            )
            if verdict.status is not None
            else None
        )
        skill_row = Skill(
            id=new_id,
            tenant_id=tenant_id,
            slug=final_slug,
            title=spec.title or final_slug,
            description=spec.description or "",
            owner_id=owner_id,
            source_kind="template",
            imported_content_sha256=bundle_sha,
            trust_status=verdict.status,
            trust_note=verdict.note,
            trust_checked_sha256=trust_checked_sha,
            template_id=template_id,
            template_skill_key=spec.name if template_id else None,
            template_content_sha256=bundle_sha if template_id else None,
        )
        created = await skill_store.create_with_files(
            session, skill_row, content=canonical_content, files=files_map
        )
        imported_by_key[raw_key] = created.skill
        created_skill_ids.append(created.skill.id)

    attached_by_slot: dict[str, list[str]] = {}
    for slot, specs in agent_skills_by_slot.items():
        skill_ids: list[str] = []
        for spec in specs:
            if spec.kind == "named":
                if spec.name in SYSTEM_SKILL_NAMES:
                    continue
                skill_ids.append(by_slug[spec.name].id)
            else:
                if spec.name in by_template_key:
                    skill_ids.append(by_template_key[spec.name].id)
                elif spec.name in reused_identical_by_key:
                    skill_ids.append(reused_identical_by_key[spec.name].id)
                elif spec.name in imported_by_key:
                    skill_ids.append(imported_by_key[spec.name].id)
                elif spec.name in by_slug:
                    skill_ids.append(by_slug[spec.name].id)
        if skill_ids:
            attached_by_slot[slot] = skill_ids
    return MaterializedTemplateSkills(
        attached_by_slot=attached_by_slot,
        created_skill_ids=tuple(created_skill_ids),
        updated_skill_ids=tuple(updated_skill_ids),
        updated_snapshots=tuple(updated_snapshots),
    )


async def update_official_template_library_skills(
    session: AsyncSession,
    *,
    owner_id: str,
    template_id: str,
    specs: list[TemplateSkillSpec],
    store: SkillStore | None = None,
) -> tuple[list[str], list[str]]:
    """Update unedited Library skills imported from an official template (exempt from Trust).

    Returns `(updated_slugs, owner_edited_slugs)`. Owner-edited skills are never
    overwritten; they are surfaced as having an update available.
    """
    skill_store = store or SkillStore()
    updated: list[str] = []
    owner_edited: list[str] = []
    for spec in specs:
        if spec.kind != "inline":
            continue
        existing = await skill_store.get_by_owner_template_key(
            session, owner_id, template_id, spec.name
        )
        if existing is None:
            continue
        bundle = await skill_store.get_bundle(session, existing.id)
        if bundle is None:
            continue
        next_content = render_skill_markdown(
            existing.slug,
            spec.description or "",
            spec.content or "",
            fallback_to_frontmatter=False,
        )
        next_files = spec.files_dict
        new_sha = skill_bundle_sha256(next_content, next_files)
        current_sha = skill_bundle_sha256(bundle.content, bundle.files)
        if current_sha == new_sha:
            if existing.template_content_sha256 != new_sha:
                await skill_store.update_fields(
                    session, existing.id, template_content_sha256=new_sha
                )
            continue
        if (
            existing.template_content_sha256 is not None
            and current_sha != existing.template_content_sha256
        ):
            owner_edited.append(existing.slug)
            continue
        await skill_store.update_fields(
            session,
            existing.id,
            title=spec.title or existing.title,
            description=spec.description or "",
            content=next_content,
            files=next_files,
            imported_content_sha256=new_sha,
            template_content_sha256=new_sha,
        )
        updated.append(existing.slug)
    return updated, owner_edited


def skill_has_template_update(
    bundle: SkillBundle, latest_template_specs: dict[str, TemplateSkillSpec]
) -> bool:
    """True when the source template (official or saved) has newer skill content
    for an owner-edited skill."""
    skill = bundle.skill
    if not skill.template_id or not skill.template_skill_key:
        return False
    spec = latest_template_specs.get(skill.template_skill_key)
    if spec is None or spec.kind != "inline":
        return False
    next_content = render_skill_markdown(
        skill.slug,
        spec.description or "",
        spec.content or "",
        fallback_to_frontmatter=False,
    )
    latest_sha = skill_bundle_sha256(next_content, spec.files_dict)
    current_sha = skill_bundle_sha256(bundle.content, bundle.files)
    return current_sha != latest_sha and skill.template_content_sha256 != latest_sha


async def skill_template_update_flags(
    session: AsyncSession,
    skills: list[Skill],
    *,
    store: SkillStore | None = None,
) -> dict[str, bool]:
    """Compute `{skill_id: template_update_available}` for template-sourced skills."""
    candidates = [s for s in skills if s.template_id and s.template_skill_key]
    if not candidates:
        return {}

    skill_store = store or SkillStore()
    specs_by_template_id: dict[str, dict[str, TemplateSkillSpec]] = {}
    for template_id in {s.template_id for s in candidates if s.template_id}:
        if template_id == BUDDY_TEMPLATE_ID:
            continue
        content: str | None = None
        if is_official(template_id):
            official = official_template(template_id)
            if official is not None:
                content = official.content
        else:
            row = await session.get(Template, template_id)
            if row is not None:
                content = row.content
        if not content:
            continue
        try:
            extracted = extract_template_agent_skills(content)
        except (TemplateSkillError, ValueError):
            continue
        spec_map: dict[str, TemplateSkillSpec] = {}
        for _, _, specs in extracted:
            for spec in specs:
                if spec.kind == "inline" and spec.name not in spec_map:
                    try:
                        spec_map[spec.name] = _strict_validate_inline_spec(spec)
                    except (TemplateSkillError, ValueError):
                        continue
        if spec_map:
            specs_by_template_id[template_id] = spec_map

    flags: dict[str, bool] = {}
    for s in candidates:
        tpl_specs = specs_by_template_id.get(s.template_id or "")
        if not tpl_specs:
            continue
        bundle = await skill_store.get_bundle(session, s.id)
        if bundle is not None and skill_has_template_update(bundle, tpl_specs):
            flags[s.id] = True
    return flags

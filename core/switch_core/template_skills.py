"""Template skill parsing, preview planning, Trust checking, import, and official updates.

Supports both:
- Named skill references (`skills: ["release-checklist"]`), resolved system-first
  then against the runner's own Library.
- Inline skill bundles (`skills: [{ name, content, title?, description?, files? }]`),
  which validate against the allowlist/cross-OS/path-length/size caps, run through
  chunked Switch Trust for user/shared templates, import into the runner's Library
  with `(template_id, template_skill_key)` reuse, and handle same-slug clashes via
  `<slug>-<template-slug>` or `use_existing`.

`switch-buddy`'s bundled system skills remain system skills on `AgentDefinition`
and are never imported into the user's editable Library.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Skill
from switch_core.db.stores.skill_store import SkillStore
from switch_core.official_templates import OFFICIAL_PREFIX
from switch_core.skill_validation import (
    compute_skill_bundle_sha256,
    extract_frontmatter_description,
    render_skill_markdown,
    validate_skill_content,
    validate_skill_description,
    validate_skill_files,
    validate_skill_name,
    validate_skill_total_bytes,
)
from switch_core.system_skills import load_template_system_skills
from switch_core.trust.skills import SkillTrustBlockedError, check_skill_bundle_trust

_SKILL_STORE = SkillStore()
_OFFICIAL_DIR = Path(__file__).resolve().parent / "official_templates"
_BUDDY_TEMPLATE_ID = f"{OFFICIAL_PREFIX}switch-buddy"

SkillPlanStatus = Literal["new", "clash", "reused", "built_in", "not_found"]


@dataclass(frozen=True)
class TemplateSkillSpec:
    """One skill entry declared on an agent in a template YAML."""

    kind: Literal["named", "inline"]
    name: str
    content: str = ""
    title: str | None = None
    description: str | None = None
    files: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SkillPlanRow:
    """Preview row for one skill on one template agent."""

    agent_slot: str
    agent_name: str
    slug: str
    status: SkillPlanStatus
    resolution_key: str
    suggested_slug: str | None = None
    existing_skill_id: str | None = None
    title: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_slot": self.agent_slot,
            "agent_name": self.agent_name,
            "slug": self.slug,
            "status": self.status,
            "resolution_key": self.resolution_key,
            "suggested_slug": self.suggested_slug,
            "existing_skill_id": self.existing_skill_id,
            "title": self.title,
        }


@dataclass(frozen=True)
class AgentSkillPlan:
    agent_slot: str
    agent_name: str
    skills: tuple[SkillPlanRow, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_slot": self.agent_slot,
            "agent_name": self.agent_name,
            "skills": [row.as_dict() for row in self.skills],
        }


class TemplateSkillTrustBlockedError(Exception):
    """Raised when Switch Trust refuses an inline skill inside a template."""

    def __init__(self, slug: str, reason: str) -> None:
        super().__init__(
            f"Switch Trust stopped the skill {slug} in this template, so nothing was created."
        )
        self.slug = slug
        self.reason = reason


class TemplateSkillMissingError(Exception):
    """Raised when a template references a named skill the runner does not have."""

    def __init__(self, slug: str) -> None:
        super().__init__(f"{slug} isn't in your Library.")
        self.slug = slug


def known_system_skills() -> dict[str, dict[str, str]]:
    """Map system skill slug -> `{name, content}` across bundled official templates."""
    found: dict[str, dict[str, str]] = {}
    if not _OFFICIAL_DIR.is_dir():
        return found
    for folder in sorted(_OFFICIAL_DIR.iterdir()):
        if not folder.is_dir():
            continue
        for entry in load_template_system_skills(folder):
            found[entry["name"]] = entry
    return found


def is_buddy_template(template_id: str | None) -> bool:
    return template_id == _BUDDY_TEMPLATE_ID


def _slugify_template_suffix(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    return cleaned or "template"


def _clashed_slug(slug: str, template_slug: str, existing_slugs: set[str]) -> str:
    suffix = _slugify_template_suffix(template_slug)
    base = f"{slug}-{suffix}"[:64].rstrip("-")
    if base not in existing_slugs:
        return base
    for n in range(2, 100):
        cand = f"{base[: 64 - len(str(n)) - 1].rstrip('-')}-{n}"
        if cand not in existing_slugs:
            return cand
    return f"{slug[:56]}-copy"


def parse_template_skill_entries(
    raw_skills: Any,
) -> tuple[list[TemplateSkillSpec], str | None]:
    """Parse an agent's `skills:` YAML list into `TemplateSkillSpec` entries.

    Accepts both short-name strings (`"release-checklist"`) and inline mappings
    (`{ name, content, title?, description?, files? }`). Returns `(specs, error)`.
    """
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
            and item["name"].strip()
            and isinstance(item.get("content"), str)
        ):
            try:
                slug = validate_skill_name(item["name"].strip())
            except ValueError as exc:
                return [], str(exc)
            raw_title = item.get("title")
            title = (
                raw_title.strip()
                if isinstance(raw_title, str) and raw_title.strip()
                else None
            )
            raw_desc = item.get("description")
            desc = raw_desc.strip() if isinstance(raw_desc, str) else None
            raw_files = item.get("files")
            files: dict[str, str] = {}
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
            specs.append(
                TemplateSkillSpec(
                    kind="inline",
                    name=slug,
                    content=item["content"],
                    title=title,
                    description=desc,
                    files=files,
                )
            )
            continue
        return (
            [],
            "each skill must be a short-name string or a mapping with string name and content.",
        )
    return specs, None


def extract_agent_skills_from_yaml(
    document: str,
) -> list[tuple[str, str, list[TemplateSkillSpec]]]:
    """Read `(agent_slot, agent_name, skill_specs)` from a v1 or v2 template YAML document."""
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
        agents = parsed.get("agents")
        if isinstance(agents, dict):
            for slot, entry in agents.items():
                if isinstance(entry, dict):
                    entries.append((str(slot), entry))
        elif isinstance(agents, list):
            for idx, entry in enumerate(agents):
                if isinstance(entry, dict):
                    slot = str(entry.get("name") or f"agent-{idx}")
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
    """Compute the preview `skill_plan` for every agent in a template."""
    if is_buddy_template(template_id):
        # switch-buddy's bundled skills stay system skills, never imported into Library.
        return []

    sys_skills = known_system_skills()
    owner_skills = await _SKILL_STORE.list_for_user(session, owner_id)
    by_slug = {s.slug: s for s in owner_skills}
    by_template_key = {
        s.template_skill_key: s
        for s in owner_skills
        if template_id is not None
        and s.template_id == template_id
        and s.template_skill_key
    }
    taken_slugs = set(by_slug.keys())

    plans: list[AgentSkillPlan] = []
    for slot, agent_name, specs in agent_skills:
        rows: list[SkillPlanRow] = []
        for spec in specs:
            res_key = f"{slot}:{spec.name}"
            if spec.kind == "named":
                if spec.name in sys_skills:
                    rows.append(
                        SkillPlanRow(
                            agent_slot=slot,
                            agent_name=agent_name,
                            slug=spec.name,
                            status="built_in",
                            resolution_key=res_key,
                            title=spec.name,
                        )
                    )
                elif spec.name in by_slug:
                    existing = by_slug[spec.name]
                    rows.append(
                        SkillPlanRow(
                            agent_slot=slot,
                            agent_name=agent_name,
                            slug=spec.name,
                            status="reused",
                            resolution_key=res_key,
                            existing_skill_id=existing.id,
                            title=existing.title,
                        )
                    )
                else:
                    rows.append(
                        SkillPlanRow(
                            agent_slot=slot,
                            agent_name=agent_name,
                            slug=spec.name,
                            status="not_found",
                            resolution_key=res_key,
                        )
                    )
                continue

            # Inline skill
            template_key = spec.name
            if template_key in by_template_key:
                prev = by_template_key[template_key]
                rows.append(
                    SkillPlanRow(
                        agent_slot=slot,
                        agent_name=agent_name,
                        slug=prev.slug,
                        status="reused",
                        resolution_key=res_key,
                        existing_skill_id=prev.id,
                        title=prev.title,
                    )
                )
            elif spec.name in by_slug:
                existing = by_slug[spec.name]
                suggested = _clashed_slug(spec.name, template_slug, taken_slugs)
                rows.append(
                    SkillPlanRow(
                        agent_slot=slot,
                        agent_name=agent_name,
                        slug=spec.name,
                        status="clash",
                        resolution_key=res_key,
                        suggested_slug=suggested,
                        existing_skill_id=existing.id,
                        title=spec.title or spec.name,
                    )
                )
            else:
                rows.append(
                    SkillPlanRow(
                        agent_slot=slot,
                        agent_name=agent_name,
                        slug=spec.name,
                        status="new",
                        resolution_key=res_key,
                        title=spec.title or spec.name,
                    )
                )
        if rows:
            plans.append(
                AgentSkillPlan(
                    agent_slot=slot,
                    agent_name=agent_name,
                    skills=tuple(rows),
                )
            )
    return plans


async def prepare_and_import_template_skills(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    owner_id: str,
    template_id: str | None,
    template_slug: str,
    agent_skills: list[tuple[str, str, list[TemplateSkillSpec]]],
    skill_resolutions: dict[str, str] | None = None,
) -> tuple[dict[str, list[dict[str, str]]], dict[str, list[str]]]:
    """Validate, Trust-check, and import template skills BEFORE creating agents.

    Returns ``(system_skills_by_slot, library_skill_ids_by_slot)``.
    Raises ``TemplateSkillMissingError``, ``TemplateSkillTrustBlockedError``,
    or ``ValueError`` before writing anything if validation or Trust fails.
    """
    resolutions = skill_resolutions or {}
    sys_skills = known_system_skills()
    is_official = bool(template_id and template_id.startswith(OFFICIAL_PREFIX))

    # 1. Validate all inline skills & check Trust BEFORE creating/modifying any rows.
    validated_inline: dict[
        str, tuple[str, str, str, dict[str, str], str]
    ] = {}  # key -> (title, desc, canonical_content, norm_files, bundle_sha)
    trust_outcomes: dict[str, tuple[str | None, str | None]] = {}

    for _slot, _agent_name, specs in agent_skills:
        for spec in specs:
            if spec.kind != "inline":
                continue
            if spec.name in validated_inline:
                continue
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
            validated_inline[spec.name] = (
                title,
                desc,
                canonical,
                norm_files,
                bundle_sha,
            )

            if not is_official:
                try:
                    outcome = await check_skill_bundle_trust(
                        sessions=session_factory,
                        tenant_id=tenant_id,
                        slug=spec.name,
                        title=title,
                        description=desc,
                        content=canonical,
                        files=norm_files,
                    )
                    trust_outcomes[spec.name] = (outcome.status, outcome.note)
                except SkillTrustBlockedError as exc:
                    raise TemplateSkillTrustBlockedError(spec.name, exc.reason) from exc
            else:
                trust_outcomes[spec.name] = (None, None)

    # 2. Resolve named skills and import/reuse inline skills inside one DB transaction.
    system_by_slot: dict[str, list[dict[str, str]]] = {}
    library_ids_by_slot: dict[str, list[str]] = {}

    async with session_factory() as session:
        owner_skills = await _SKILL_STORE.list_for_user(session, owner_id)
        by_slug = {s.slug: s for s in owner_skills}
        by_template_key = {
            s.template_skill_key: s
            for s in owner_skills
            if template_id is not None
            and s.template_id == template_id
            and s.template_skill_key
        }
        taken_slugs = set(by_slug.keys())
        imported_in_run: dict[str, Skill] = {}

        for slot, _agent_name, specs in agent_skills:
            slot_sys: list[dict[str, str]] = []
            slot_lib: list[str] = []
            for spec in specs:
                res_key = f"{slot}:{spec.name}"
                choice = (
                    resolutions.get(res_key) or resolutions.get(spec.name) or "suffix"
                )

                if spec.kind == "named":
                    if spec.name in sys_skills:
                        slot_sys.append(sys_skills[spec.name])
                    elif spec.name in by_slug:
                        slot_lib.append(by_slug[spec.name].id)
                    else:
                        raise TemplateSkillMissingError(spec.name)
                    continue

                # Inline skill: reuse if already imported for this template_id + key
                if spec.name in imported_in_run:
                    slot_lib.append(imported_in_run[spec.name].id)
                    continue
                if spec.name in by_template_key:
                    slot_lib.append(by_template_key[spec.name].id)
                    continue
                if spec.name in by_slug and choice == "use_existing":
                    slot_lib.append(by_slug[spec.name].id)
                    continue

                final_slug = (
                    _clashed_slug(spec.name, template_slug, taken_slugs)
                    if spec.name in by_slug
                    else spec.name
                )
                taken_slugs.add(final_slug)

                title, desc, canonical, norm_files, bundle_sha = validated_inline[
                    spec.name
                ]
                if final_slug != spec.name:
                    canonical = render_skill_markdown(
                        final_slug,
                        desc,
                        canonical,
                        fallback_to_frontmatter=not bool(desc),
                    )
                    bundle_sha = compute_skill_bundle_sha256(canonical, norm_files)

                trust_status, trust_note = trust_outcomes.get(spec.name, (None, None))
                skill_row = Skill(
                    tenant_id=tenant_id,
                    slug=final_slug,
                    title=title,
                    description=desc,
                    owner_id=owner_id,
                    source_kind="template",
                    imported_content_sha256=bundle_sha,
                    imported_at=datetime.now(UTC),
                    template_id=template_id,
                    template_skill_key=spec.name if template_id else None,
                    template_content_sha256=bundle_sha if template_id else None,
                    template_update_available=False,
                    trust_status=trust_status,
                    trust_note=trust_note,
                )
                created = await _SKILL_STORE.create_with_files(
                    session, skill_row, content=canonical, files=norm_files
                )
                by_slug[final_slug] = created.skill
                if template_id:
                    by_template_key[spec.name] = created.skill
                imported_in_run[spec.name] = created.skill
                slot_lib.append(created.skill.id)

            if slot_sys:
                system_by_slot[slot] = slot_sys
            if slot_lib:
                library_ids_by_slot[slot] = slot_lib

        await session.commit()

    return system_by_slot, library_ids_by_slot


async def update_official_template_imported_skills(
    session: AsyncSession,
    *,
    template_id: str,
    document: str,
) -> list[str]:
    """Bring Library skills imported from an official template up to its current revision.

    Exempt from Switch Trust (official server-shipped templates). Unedited skills
    (current bundle SHA matches ``template_content_sha256``) update in place;
    owner-edited skills stay untouched and have ``template_update_available`` set
    to True. Returns IDs of attached agents whose definitions should be bumped.
    """
    if is_buddy_template(template_id):
        return []

    agent_skills = extract_agent_skills_from_yaml(document)
    inline_by_key: dict[str, TemplateSkillSpec] = {}
    for _slot, _name, specs in agent_skills:
        for spec in specs:
            if spec.kind == "inline":
                inline_by_key[spec.name] = spec
    if not inline_by_key:
        return []

    imported_rows = await _SKILL_STORE.list_for_template(session, template_id)
    affected_agent_ids: set[str] = set()

    for skill in imported_rows:
        key = skill.template_skill_key
        if not key or key not in inline_by_key:
            continue
        spec = inline_by_key[key]
        bundle = await _SKILL_STORE.get_bundle(session, skill.id)
        if bundle is None:
            continue

        desc = validate_skill_description(
            spec.description
            if spec.description is not None
            else extract_frontmatter_description(spec.content)
        )
        new_canonical = render_skill_markdown(
            skill.slug,
            desc,
            spec.content,
            fallback_to_frontmatter=not bool(desc),
        )
        new_files = validate_skill_files(spec.files, enforce_allowlist=True)
        new_sha = compute_skill_bundle_sha256(new_canonical, new_files)

        if skill.template_content_sha256 == new_sha:
            continue

        current_sha = compute_skill_bundle_sha256(bundle.content, bundle.files)
        if (
            skill.template_content_sha256
            and current_sha == skill.template_content_sha256
        ):
            # Unedited by owner: update in place (exempt from Trust).
            await _SKILL_STORE.update_fields(
                session,
                skill.id,
                title=spec.title or skill.title,
                description=desc,
                content=new_canonical,
                files=new_files,
                template_content_sha256=new_sha,
                template_update_available=False,
            )
            agents = await _SKILL_STORE.list_skill_agents(session, skill.id)
            affected_agent_ids.update(a.id for a in agents)
        else:
            # Owner edited their copy: leave untouched and flag update available.
            await _SKILL_STORE.update_fields(
                session,
                skill.id,
                template_update_available=True,
            )

    return sorted(affected_agent_ids)

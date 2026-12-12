"""Gateway REST routes for MVP Library skills and agent attachments."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import UploadFile as StarletteUploadFile

from switch_core.config import SwitchConfig
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentDefinition,
    Skill,
    User,
    agent_user_skills,
    require_tenant_id,
)
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.server_settings_store import (
    ensure_skill_usage_counted_since_unscoped,
)
from switch_core.db.stores.skill_store import SkillBundle, SkillStore
from switch_core.db.stores.skill_usage_store import SkillUsageStats, SkillUsageStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_config,
    get_session,
    get_session_factory,
    get_trust_client,
    get_user_store,
)
from switch_core.gateway.skills_settings import require_github_import_enabled
from switch_core.request_validation import public_errors
from switch_core.skill_import import (
    MAX_FOLDER_UPLOAD_BYTES,
    MAX_ZIP_UPLOAD_BYTES,
    ImportedSkillDraft,
    SkillImportError,
    extract_folder_skill,
    extract_zip_skill,
    fetch_github_skill,
    parse_github_skill_url,
)
from switch_core.skill_validation import (
    MAX_SKILLS,
    compute_skill_diff,
    extract_frontmatter_description,
    extract_frontmatter_name,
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
from switch_core.skills_notify import (
    SkillsChangeNotifier as SkillsChangeNotifier,
)
from switch_core.skills_notify import (
    notify_agent_skills_changed,
    nudge_after_commit,
)
from switch_core.skills_notify import (
    set_skills_change_notifier as set_skills_change_notifier,
)
from switch_core.telemetry.skills import agent_usage_tracked
from switch_core.trust.client import NullTrustClient, TrustClient
from switch_core.trust.skills import SkillTrustVerdict, check_skill_trust

router = APIRouter()
logger = logging.getLogger(__name__)
_skill_store = SkillStore()
_skill_usage_store = SkillUsageStore()
_definition_store = AgentDefinitionStore()


def get_skill_store() -> SkillStore:
    return _skill_store


_ISOLATED_SKILLS_FEATURE = "skills.isolated"


class SkillAttachedAgent(BaseModel):
    id: str
    name: str
    display_name: str | None = None
    controller_supports_skills: bool | None = None
    usage_30d_count: int = 0
    last_used_at: str | None = None
    usage_tracked: bool = True


class SkillSummary(BaseModel):
    id: str
    slug: str
    title: str
    description: str
    owner_id: str
    owner_name: str | None = None
    attached_agents_count: int = 0
    file_count: int = 1
    source_url: str | None = None
    source_kind: str | None = None
    imported_at: str | None = None
    trust_status: str | None = None
    trust_note: str | None = None
    saved_by_agent_id: str | None = None
    saved_by_agent_name: str | None = None
    template_id: str | None = None
    template_update_available: bool = False
    # Workspace-wide 30-day load count on `/gateway/skills` and `/gateway/skills/{id}`;
    # scoped to the requested agent on `/gateway/agents/{agent_id}/skills`.
    usage_30d_count: int = 0
    # Latest UTC load timestamp within the 30-day window (same scope as `usage_30d_count`).
    last_used_at: str | None = None
    # UTC timestamp when usage counting began on this deployment.
    usage_counted_since: str | None = None
    # Populated on `/gateway/agents/{agent_id}/skills`: whether loads are tracked for that agent.
    usage_tracked: bool | None = None
    # True when at least one attached agent's provider does not track skill loads (e.g. Codex).
    has_untracked_agents: bool = False
    # When this skill was attached to the agent (populated on `/gateway/agents/{agent_id}/skills`).
    attached_at: str | None = None
    created_at: str
    updated_at: str


class SkillDetail(SkillSummary):
    content: str
    files: dict[str, str] = Field(default_factory=dict)
    attached_agents: list[SkillAttachedAgent] = Field(default_factory=list)
    edited_since_import: bool = False
    template_id: str | None = None
    template_update_available: bool = False


class SkippedImportFileOut(BaseModel):
    path: str
    reason: str


class SkillDiffOut(BaseModel):
    changed: int
    added: int
    removed: int


class SkillImportJsonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["github", "folder"] | None = None
    url: str | None = None
    files: dict[str, str] | None = None
    folder_name: str | None = None
    confirm: bool = False
    preview_sha256: str | None = None


class PreviewImportFileOut(BaseModel):
    path: str
    size_bytes: int


class SkillImportResponse(BaseModel):
    status: Literal["imported", "confirmation_required"]
    slug: str
    title: str
    description: str
    renamed_from: str | None = None
    existing_skill_id: str | None = None
    files: list[PreviewImportFileOut] = Field(default_factory=list)
    skipped_files: list[SkippedImportFileOut] = Field(default_factory=list)
    file_count: int = 1
    source_url: str | None = None
    source_kind: str
    preview_sha256: str
    skill: SkillDetail | None = None


class SkillReimportResponse(BaseModel):
    status: Literal["reimported", "confirmation_required"]
    diff: SkillDiffOut
    edited_since_import: bool
    renamed_from: str | None = None
    files: list[PreviewImportFileOut] = Field(default_factory=list)
    skipped_files: list[SkippedImportFileOut] = Field(default_factory=list)
    source_url: str | None = None
    source_kind: str
    preview_sha256: str
    skill: SkillDetail | None = None


class SkillCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str | None = None
    title: str | None = None
    description: str = ""
    content: str
    files: dict[str, str] = Field(default_factory=dict)

    @field_validator("slug")
    @classmethod
    def _slug_ok(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return validate_skill_name(v)

    @field_validator("description")
    @classmethod
    def _description_ok(cls, v: str) -> str:
        return validate_skill_description(v)

    @field_validator("content")
    @classmethod
    def _content_ok(cls, v: str) -> str:
        return validate_skill_content(v)

    @field_validator("files")
    @classmethod
    def _files_ok(cls, v: dict[str, str]) -> dict[str, str]:
        return validate_skill_files(v, strict=True) or {}

    @model_validator(mode="after")
    def _total_ok(self) -> SkillCreateRequest:
        if self.slug is None:
            fm_name = extract_frontmatter_name(self.content)
            if not fm_name:
                raise ValueError(
                    "skill name is required (either in `slug` or SKILL.md frontmatter `name`)"
                )
            self.slug = validate_skill_name(fm_name)
        if not self.description:
            fm_desc = extract_frontmatter_description(self.content)
            if fm_desc:
                self.description = validate_skill_description(fm_desc)
        validate_skill_total_bytes(self.content, self.files)
        return self


class SkillUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str | None = None
    title: str | None = None
    description: str | None = None
    content: str | None = None
    files: dict[str, str] | None = None

    @field_validator("slug")
    @classmethod
    def _slug_ok(cls, v: str | None) -> str | None:
        return None if v is None else validate_skill_name(v)

    @field_validator("description")
    @classmethod
    def _description_ok(cls, v: str | None) -> str | None:
        return None if v is None else validate_skill_description(v)

    @field_validator("content")
    @classmethod
    def _content_ok(cls, v: str | None) -> str | None:
        return None if v is None else validate_skill_content(v)


def _effective_trust_fields(
    skill: Skill, *, current_bundle_sha256: str | None
) -> tuple[str | None, str | None]:
    """Return `(trust_status, trust_note)` only when `trust_checked_sha256`
    matches the skill's current content hash; otherwise report unchecked."""
    if (
        not skill.trust_status
        or not skill.trust_checked_sha256
        or not current_bundle_sha256
    ):
        return None, None
    expected = skill_trust_content_sha256(
        slug=skill.slug,
        title=skill.title,
        description=skill.description,
        bundle_sha256=current_bundle_sha256,
    )
    if skill.trust_checked_sha256 != expected:
        return None, None
    return skill.trust_status, skill.trust_note


def _iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


async def _get_usage_counted_since_iso(
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> str | None:
    if session_factory is None:
        return None
    started_at = await ensure_skill_usage_counted_since_unscoped(session_factory)
    return started_at.isoformat()


async def _skills_with_untracked_agents(
    session: AsyncSession, skill_ids: list[str]
) -> set[str]:
    """Return the subset of `skill_ids` attached to at least one untracked agent
    (e.g. Codex), computed in a single join."""
    if not skill_ids:
        return set()
    tenant_id = require_tenant_id()
    rows = (
        await session.execute(
            select(
                agent_user_skills.c.skill_id,
                Agent,
                AgentDefinition.definition,
            )
            .join(
                Agent,
                (Agent.tenant_id == agent_user_skills.c.tenant_id)
                & (Agent.id == agent_user_skills.c.agent_id),
            )
            .outerjoin(
                AgentDefinition,
                (AgentDefinition.tenant_id == Agent.tenant_id)
                & (AgentDefinition.agent_id == Agent.id),
            )
            .where(
                agent_user_skills.c.tenant_id == tenant_id,
                agent_user_skills.c.skill_id.in_(skill_ids),
            )
        )
    ).all()
    untracked: set[str] = set()
    for skill_id, agent, defn in rows:
        if skill_id in untracked:
            continue
        if not agent_usage_tracked(agent, defn if isinstance(defn, dict) else None):
            untracked.add(skill_id)
    return untracked


async def _agent_usage_tracked_map(
    session: AsyncSession, agents: list[Agent]
) -> dict[str, bool]:
    if not agents:
        return {}
    tenant_id = require_tenant_id()
    agent_ids = [a.id for a in agents]
    rows = (
        await session.execute(
            select(AgentDefinition.agent_id, AgentDefinition.definition).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id.in_(agent_ids),
            )
        )
    ).all()
    defs: dict[str, dict[str, Any]] = {
        aid: defn for aid, defn in rows if isinstance(defn, dict)
    }
    return {a.id: agent_usage_tracked(a, defs.get(a.id)) for a in agents}


def _to_summary(
    skill: Skill,
    *,
    owner_name: str | None,
    attached_agents_count: int,
    file_count: int,
    bundle_sha256: str | None = None,
    saved_by_agent_name: str | None = None,
    template_update_available: bool = False,
    usage: SkillUsageStats | None = None,
    usage_counted_since: str | None = None,
    usage_tracked: bool | None = None,
    has_untracked_agents: bool = False,
    attached_at: datetime | None = None,
) -> SkillSummary:
    trust_status, trust_note = _effective_trust_fields(
        skill, current_bundle_sha256=bundle_sha256
    )
    return SkillSummary(
        id=skill.id,
        slug=skill.slug,
        title=skill.title,
        description=skill.description,
        owner_id=skill.owner_id,
        owner_name=owner_name,
        attached_agents_count=attached_agents_count,
        file_count=file_count,
        source_url=skill.source_url,
        source_kind=skill.source_kind,
        imported_at=_iso(skill.imported_at),
        trust_status=trust_status,
        trust_note=trust_note,
        saved_by_agent_id=skill.saved_by_agent_id,
        saved_by_agent_name=saved_by_agent_name,
        template_id=skill.template_id,
        template_update_available=template_update_available,
        usage_30d_count=usage.load_count if usage is not None else 0,
        last_used_at=(
            usage.last_used_at.isoformat()
            if usage is not None and usage.last_used_at is not None
            else None
        ),
        usage_counted_since=usage_counted_since,
        usage_tracked=usage_tracked,
        has_untracked_agents=has_untracked_agents,
        attached_at=attached_at.isoformat() if attached_at is not None else None,
        created_at=_iso(skill.created_at) or "",
        updated_at=_iso(skill.updated_at) or "",
    )


async def _controller_skill_support(
    session: AsyncSession, agent_ids: list[str]
) -> dict[str, bool]:
    """Map managed agent IDs to whether their controller advertises `skills.isolated`."""
    if not agent_ids:
        return {}
    tenant_id = require_tenant_id()
    rows = (
        await session.execute(
            select(AgentDefinition.agent_id, AgentController.features)
            .outerjoin(
                AgentController,
                (AgentController.id == AgentDefinition.controller_id)
                & (AgentController.tenant_id == AgentDefinition.tenant_id),
            )
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id.in_(agent_ids),
            )
        )
    ).all()
    return {
        agent_id: _ISOLATED_SKILLS_FEATURE in (features or [])
        for agent_id, features in rows
    }


def _is_edited_since_import(bundle: SkillBundle) -> bool:
    expected = bundle.skill.imported_content_sha256
    if not expected:
        return False
    return skill_bundle_sha256(bundle.content, bundle.files) != expected


def _usage_last_used_iso(stats: SkillUsageStats | None) -> str | None:
    if stats is None or stats.last_used_at is None:
        return None
    return stats.last_used_at.isoformat()


def _to_detail(
    bundle: SkillBundle,
    *,
    owner_name: str | None,
    attached_agents: list[Agent],
    skill_support: dict[str, bool] | None = None,
    saved_by_agent_name: str | None = None,
    template_update_available: bool = False,
    usage: SkillUsageStats | None = None,
    usage_by_agent: dict[str, SkillUsageStats] | None = None,
    usage_counted_since: str | None = None,
    usage_tracked_by_agent: dict[str, bool] | None = None,
) -> SkillDetail:
    skill = bundle.skill
    support = skill_support or {}
    per_agent_usage = usage_by_agent or {}
    tracked_map = usage_tracked_by_agent or {}
    current_bundle_sha = skill_bundle_sha256(bundle.content, bundle.files)
    trust_status, trust_note = _effective_trust_fields(
        skill, current_bundle_sha256=current_bundle_sha
    )
    return SkillDetail(
        id=skill.id,
        slug=skill.slug,
        title=skill.title,
        description=skill.description,
        owner_id=skill.owner_id,
        owner_name=owner_name,
        attached_agents_count=len(attached_agents),
        file_count=bundle.file_count,
        source_url=skill.source_url,
        source_kind=skill.source_kind,
        imported_at=_iso(skill.imported_at),
        trust_status=trust_status,
        trust_note=trust_note,
        saved_by_agent_id=skill.saved_by_agent_id,
        saved_by_agent_name=saved_by_agent_name,
        usage_30d_count=usage.load_count if usage is not None else 0,
        last_used_at=_usage_last_used_iso(usage),
        usage_counted_since=usage_counted_since,
        has_untracked_agents=any(
            not tracked_map.get(a.id, True) for a in attached_agents
        ),
        created_at=_iso(skill.created_at) or "",
        updated_at=_iso(skill.updated_at) or "",
        content=bundle.content,
        files=dict(bundle.files),
        attached_agents=[
            SkillAttachedAgent(
                id=a.id,
                name=a.name,
                display_name=a.display_name,
                controller_supports_skills=support.get(a.id),
                usage_30d_count=(
                    per_agent_usage[a.id].load_count if a.id in per_agent_usage else 0
                ),
                last_used_at=_usage_last_used_iso(per_agent_usage.get(a.id)),
                usage_tracked=tracked_map.get(a.id, True),
            )
            for a in attached_agents
        ],
        edited_since_import=_is_edited_since_import(bundle),
        template_id=skill.template_id,
        template_update_available=template_update_available,
    )


async def _require_owned_skill(
    session: AsyncSession, store: SkillStore, skill_id: str, user: User
) -> Skill:
    skill = await store.get(session, skill_id)
    if skill is None or skill.owner_id != user.id:
        raise HTTPException(status_code=404, detail="Skill not found")
    return skill


async def _require_owned_bundle(
    session: AsyncSession, store: SkillStore, skill_id: str, user: User
) -> SkillBundle:
    bundle = await store.get_bundle(session, skill_id)
    if bundle is None or bundle.skill.owner_id != user.id:
        raise HTTPException(status_code=404, detail="Skill not found")
    return bundle


async def _require_owned_agent(
    session: AsyncSession, agent_store: AgentStore, agent_id: str, user: User
) -> Agent:
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if agent.owner_id != user.id:
        raise HTTPException(
            status_code=403, detail="Only the agent's owner can manage its skills"
        )
    return agent


@router.get("/skills", response_model=list[SkillSummary])
async def list_skills(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> list[SkillSummary]:
    skills = await store.list_for_user(session, user.id)
    ids = [s.id for s in skills]
    counts = await store.attached_agent_counts(session, ids)
    file_counts = await store.file_counts(session, ids)
    bundle_hashes = await store.bundle_hashes(session, ids)
    agent_names = await store.saved_by_agent_names(session, skills)
    usage_by_skill = await _skill_usage_store.usage_for_skills(session, ids)
    untracked_skill_ids = await _skills_with_untracked_agents(session, ids)
    counted_since = await _get_usage_counted_since_iso(session_factory)
    return [
        _to_summary(
            s,
            owner_name=user.name,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
            bundle_sha256=bundle_hashes.get(s.id),
            saved_by_agent_name=(
                agent_names.get(s.saved_by_agent_id)
                if s.saved_by_agent_id is not None
                else None
            ),
            usage=usage_by_skill.get(s.id),
            usage_counted_since=counted_since,
            has_untracked_agents=s.id in untracked_skill_ids,
        )
        for s in skills
    ]


_FRONTMATTER_RE = re.compile(r"^---\s*\n.*?\n---\s*(?:\n|$)", re.DOTALL)
_H1_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.MULTILINE)


def _extract_title_from_skill_md(
    content: str, *, original_frontmatter_name: str, fallback_slug: str
) -> str:
    """Derive a human-readable title from SKILL.md H1 heading, frontmatter name, or slug."""
    body = _FRONTMATTER_RE.sub("", content, count=1)
    match = _H1_RE.search(body)
    if match:
        heading = match.group(1).strip()
        if heading:
            return heading[:120]
    fm_name = original_frontmatter_name.strip()
    if fm_name:
        return fm_name[:120]
    return fallback_slug


async def _resolve_unique_slug(
    session: AsyncSession, store: SkillStore, owner_id: str, desired_slug: str
) -> tuple[str, str | None, str | None]:
    """Return `(final_slug, renamed_from, existing_skill_id)` auto-suffixing `-2`, `-3`, ... on collision."""
    existing = await store.get_by_owner_slug(session, owner_id, desired_slug)
    if existing is None:
        return desired_slug, None, None
    for idx in range(2, 1000):
        suffix = f"-{idx}"
        base = desired_slug[: 64 - len(suffix)].rstrip("-_") or "skill"
        candidate = validate_skill_name(f"{base}{suffix}")
        if await store.get_by_owner_slug(session, owner_id, candidate) is None:
            return candidate, desired_slug, existing.id
    raise HTTPException(
        status_code=409,
        detail=f"You already have too many skills named '{desired_slug}'",
    )


def _preview_files_out(
    canonical_content: str, files: dict[str, str]
) -> list[PreviewImportFileOut]:
    out = [
        PreviewImportFileOut(
            path="SKILL.md", size_bytes=len(canonical_content.encode("utf-8"))
        )
    ]
    for path, text in sorted(files.items()):
        out.append(
            PreviewImportFileOut(path=path, size_bytes=len(text.encode("utf-8")))
        )
    return out


async def _run_skill_trust_or_422(
    trust_client: TrustClient,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    target_id: str,
    slug: str,
    title: str,
    description: str,
    content: str,
    files: dict[str, str],
) -> SkillTrustVerdict:
    """Run chunked Switch Trust checks and raise 422 `trust_blocked` if refused."""
    if isinstance(trust_client, NullTrustClient):
        return SkillTrustVerdict(status=None, note=None, blocked=False)
    verdict = await check_skill_trust(
        trust_client,
        session_factory,
        tenant_id=tenant_id,
        target_id=target_id,
        slug=slug,
        title=title,
        description=description,
        content=content,
        files=files,
    )
    if verdict.blocked:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "trust_blocked",
                "message": verdict.block_reason or "Switch Trust blocked this skill.",
            },
        )
    return verdict


@dataclass(slots=True)
class _ParsedImportPayload:
    source: str  # "github" | "zip" | "folder" | ""
    confirm: bool = False
    preview_sha256: str | None = None
    url: str | None = None
    zip_bytes: bytes | None = None
    folder_files: list[tuple[str, bytes]] | None = None
    fallback_name: str = "imported-skill"


def _stem_fallback(filename: str | None) -> str:
    if not filename:
        return "imported-skill"
    base = posixpath.basename(filename.replace("\\", "/"))
    stem = base[:-4] if base.lower().endswith(".zip") else base
    return stem.strip() or "imported-skill"


async def _parse_import_payload(
    request: Request, *, allow_empty_for_reimport: bool = False
) -> _ParsedImportPayload:
    content_type = (request.headers.get("content-type") or "").lower()
    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        confirm = str(form.get("confirm") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        preview_sha256 = str(form.get("preview_sha256") or "").strip() or None
        source = str(form.get("source") or "").strip().lower()
        url = str(form.get("url") or "").strip() or None

        zip_file = form.get("file")
        if isinstance(zip_file, StarletteUploadFile):
            raw = await zip_file.read(MAX_ZIP_UPLOAD_BYTES + 1)
            if len(raw) > MAX_ZIP_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "upload_too_large",
                        "message": "That zip is too big to upload (more than 3.8 MB, or more than 5,000 files).",
                    },
                )
            return _ParsedImportPayload(
                source="zip",
                confirm=confirm,
                preview_sha256=preview_sha256,
                zip_bytes=raw,
                fallback_name=_stem_fallback(zip_file.filename),
            )

        if url:
            return _ParsedImportPayload(
                source="github",
                confirm=confirm,
                preview_sha256=preview_sha256,
                url=url,
            )
        if allow_empty_for_reimport and not source:
            return _ParsedImportPayload(
                source="", confirm=confirm, preview_sha256=preview_sha256
            )
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_import_request",
                "message": "Provide a zip file, folder files, or GitHub URL to import.",
            },
        )

    raw_body = await request.body()
    if not raw_body.strip():
        if allow_empty_for_reimport:
            return _ParsedImportPayload(source="", confirm=False)
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_import_request",
                "message": "Provide a zip file, folder files, or GitHub URL to import.",
            },
        )
    try:
        parsed_json = SkillImportJsonRequest.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=public_errors(exc)) from exc

    if parsed_json.source == "github" or (
        parsed_json.source is None and parsed_json.url is not None
    ):
        if not parsed_json.url or not parsed_json.url.strip():
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "invalid_github_url",
                    "message": "GitHub URL is required",
                },
            )
        return _ParsedImportPayload(
            source="github",
            confirm=parsed_json.confirm,
            preview_sha256=(parsed_json.preview_sha256 or "").strip() or None,
            url=parsed_json.url.strip(),
        )

    if parsed_json.source == "folder" or parsed_json.files is not None:
        folder_entries: list[tuple[str, bytes]] = []
        total_bytes = 0
        for rel_path, text in (parsed_json.files or {}).items():
            encoded = text.encode("utf-8")
            total_bytes += len(encoded)
            if total_bytes > MAX_FOLDER_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "upload_too_large",
                        "message": f"Folder upload exceeds {MAX_FOLDER_UPLOAD_BYTES // 1024} KB limit",
                    },
                )
            folder_entries.append((rel_path, encoded))
        if not folder_entries:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "invalid_import_request",
                    "message": "Folder upload must include at least one file.",
                },
            )
        return _ParsedImportPayload(
            source="folder",
            confirm=parsed_json.confirm,
            preview_sha256=(parsed_json.preview_sha256 or "").strip() or None,
            folder_files=folder_entries,
            fallback_name=(parsed_json.folder_name or "").strip() or "imported-skill",
        )

    if allow_empty_for_reimport:
        return _ParsedImportPayload(
            source="",
            confirm=parsed_json.confirm,
            preview_sha256=(parsed_json.preview_sha256 or "").strip() or None,
        )
    raise HTTPException(
        status_code=400,
        detail={
            "code": "invalid_import_request",
            "message": "Provide a zip file, folder files, or GitHub URL to import.",
        },
    )


def _raise_import_http_error(exc: SkillImportError) -> None:
    detail: dict[str, Any] = {"code": exc.code, "message": str(exc)}
    if exc.candidate_paths:
        detail["candidate_paths"] = exc.candidate_paths
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


async def _fetch_draft_from_payload(
    session: AsyncSession,
    config: SwitchConfig,
    payload: _ParsedImportPayload,
    *,
    user_id: str,
    action: str,
) -> ImportedSkillDraft:
    try:
        if payload.source == "github":
            await require_github_import_enabled(session, config)
            assert payload.url is not None
            parsed = parse_github_skill_url(payload.url)
            ref_hint = parsed.rest_segments[0] if parsed.rest_segments else "default"
            logger.info(
                "Fetching GitHub skill: action=%s mode=%s user_id=%s workspace_id=%s repo=%r ref=%r",
                action,
                "confirm" if payload.confirm else "preview",
                user_id,
                require_tenant_id(),
                f"{parsed.owner}/{parsed.repo}",
                ref_hint,
            )
            return await fetch_github_skill(payload.url)
        if payload.source == "zip":
            assert payload.zip_bytes is not None
            return await extract_zip_skill(
                payload.zip_bytes, fallback_name=payload.fallback_name
            )
        if payload.source == "folder":
            assert payload.folder_files is not None
            return extract_folder_skill(
                payload.folder_files, fallback_name=payload.fallback_name
            )
    except SkillImportError as exc:
        _raise_import_http_error(exc)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raise HTTPException(
        status_code=400,
        detail={
            "code": "invalid_import_request",
            "message": "Unsupported import source.",
        },
    )


def _is_duplicate_slug_error(exc: IntegrityError) -> bool:
    orig = exc.orig
    constraint = getattr(orig, "constraint_name", None)
    if constraint is None:
        diag = getattr(orig, "diag", None)
        constraint = getattr(diag, "constraint_name", None)
    if constraint == "uq_user_skills_tenant_owner_slug":
        return True
    return "uq_user_skills_tenant_owner_slug" in str(orig or exc)


@router.post("/skills", response_model=SkillDetail, status_code=201)
async def create_skill(
    body: SkillCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    trust_client: Annotated[TrustClient, Depends(get_trust_client)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> SkillDetail:
    assert body.slug is not None
    existing = await store.get_by_owner_slug(session, user.id, body.slug)
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"You already have a skill named '{body.slug}'",
        )
    description = body.description
    try:
        canonical_content = render_skill_markdown(
            body.slug,
            description,
            body.content,
            fallback_to_frontmatter=not bool(body.description),
        )
        validate_skill_content(canonical_content)
        validate_skill_total_bytes(canonical_content, body.files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    title = (body.title or "").strip() or body.slug
    new_skill_id = str(uuid.uuid4())
    verdict = await _run_skill_trust_or_422(
        trust_client,
        session_factory,
        tenant_id=require_tenant_id(),
        target_id=new_skill_id,
        slug=body.slug,
        title=title,
        description=description,
        content=canonical_content,
        files=body.files,
    )
    create_bundle_sha = skill_bundle_sha256(canonical_content, body.files)
    create_trust_sha = (
        skill_trust_content_sha256(
            slug=body.slug,
            title=title,
            description=description,
            bundle_sha256=create_bundle_sha,
        )
        if verdict.status is not None
        else None
    )
    skill = Skill(
        id=new_skill_id,
        tenant_id=require_tenant_id(),
        slug=body.slug,
        title=title,
        description=description,
        owner_id=user.id,
        trust_status=verdict.status,
        trust_note=verdict.note,
        trust_checked_sha256=create_trust_sha,
    )
    try:
        created = await store.create_with_files(
            session, skill, content=canonical_content, files=body.files
        )
        await session.commit()
        await session.refresh(created.skill)
    except IntegrityError as exc:
        await session.rollback()
        if _is_duplicate_slug_error(exc):
            raise HTTPException(
                status_code=409,
                detail=f"You already have a skill named '{body.slug}'",
            ) from exc
        raise
    counted_since = await _get_usage_counted_since_iso(session_factory)
    return _to_detail(
        created,
        owner_name=user.name,
        attached_agents=[],
        usage_counted_since=counted_since,
    )


@router.post("/skills/import", response_model=SkillImportResponse)
async def import_skill(
    request: Request,
    response: Response,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    trust_client: Annotated[TrustClient, Depends(get_trust_client)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> SkillImportResponse:
    payload = await _parse_import_payload(request, allow_empty_for_reimport=False)
    draft = await _fetch_draft_from_payload(
        session, config, payload, user_id=user.id, action="import"
    )
    final_slug, renamed_from, existing_skill_id = await _resolve_unique_slug(
        session, store, user.id, draft.slug
    )
    title = _extract_title_from_skill_md(
        draft.content,
        original_frontmatter_name=draft.original_frontmatter_name,
        fallback_slug=final_slug,
    )
    try:
        canonical_content = render_skill_markdown(
            final_slug,
            draft.description,
            draft.content,
            fallback_to_frontmatter=not bool(draft.description),
        )
        validate_skill_content(canonical_content)
        validate_skill_total_bytes(canonical_content, draft.files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    bundle_sha = skill_bundle_sha256(canonical_content, draft.files)
    preview_files = _preview_files_out(canonical_content, draft.files)
    skipped_out = [
        SkippedImportFileOut(path=item.path, reason=item.reason)
        for item in draft.skipped_files
    ]
    if not payload.confirm:
        response.status_code = 200
        return SkillImportResponse(
            status="confirmation_required",
            slug=final_slug,
            title=title,
            description=draft.description,
            renamed_from=renamed_from,
            existing_skill_id=existing_skill_id,
            files=preview_files,
            skipped_files=skipped_out,
            file_count=1 + len(draft.files),
            source_url=draft.source_url,
            source_kind=draft.source_kind,
            preview_sha256=bundle_sha,
            skill=None,
        )

    if not payload.preview_sha256:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "preview_required",
                "message": "Preview the import before confirming.",
            },
        )
    if payload.preview_sha256 != bundle_sha:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "preview_changed",
                "message": "The source changed after the preview. Review the updated preview before confirming.",
            },
        )

    new_skill_id = str(uuid.uuid4())
    verdict = await _run_skill_trust_or_422(
        trust_client,
        session_factory,
        tenant_id=require_tenant_id(),
        target_id=new_skill_id,
        slug=final_slug,
        title=title,
        description=draft.description,
        content=canonical_content,
        files=draft.files,
    )
    import_trust_sha = (
        skill_trust_content_sha256(
            slug=final_slug,
            title=title,
            description=draft.description,
            bundle_sha256=bundle_sha,
        )
        if verdict.status is not None
        else None
    )
    skill = Skill(
        id=new_skill_id,
        tenant_id=require_tenant_id(),
        slug=final_slug,
        title=title,
        description=draft.description,
        owner_id=user.id,
        source_url=draft.source_url,
        source_kind=draft.source_kind,
        imported_content_sha256=bundle_sha,
        imported_at=datetime.now(UTC),
        trust_status=verdict.status,
        trust_note=verdict.note,
        trust_checked_sha256=import_trust_sha,
    )
    try:
        created = await store.create_with_files(
            session, skill, content=canonical_content, files=draft.files
        )
        await session.commit()
        await session.refresh(created.skill)
    except IntegrityError as exc:
        await session.rollback()
        if _is_duplicate_slug_error(exc):
            raise HTTPException(
                status_code=409,
                detail=f"You already have a skill named '{final_slug}'",
            ) from exc
        raise
    response.status_code = 201
    counted_since = await _get_usage_counted_since_iso(session_factory)
    detail = _to_detail(
        created,
        owner_name=user.name,
        attached_agents=[],
        usage_counted_since=counted_since,
    )
    return SkillImportResponse(
        status="imported",
        slug=detail.slug,
        title=detail.title,
        description=detail.description,
        renamed_from=renamed_from,
        existing_skill_id=existing_skill_id,
        files=preview_files,
        skipped_files=skipped_out,
        file_count=detail.file_count,
        source_url=detail.source_url,
        source_kind=draft.source_kind,
        preview_sha256=bundle_sha,
        skill=detail,
    )


@router.post("/skills/{skill_id}/reimport", response_model=SkillReimportResponse)
async def reimport_skill(
    skill_id: str,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    trust_client: Annotated[TrustClient, Depends(get_trust_client)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> SkillReimportResponse:
    bundle = await _require_owned_bundle(session, store, skill_id, user)
    skill = bundle.skill
    payload = await _parse_import_payload(request, allow_empty_for_reimport=True)
    if not payload.source:
        if skill.source_kind == "github" and skill.source_url:
            payload = _ParsedImportPayload(
                source="github",
                confirm=payload.confirm,
                preview_sha256=payload.preview_sha256,
                url=skill.source_url,
            )
        else:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "source_required",
                    "message": "Provide a zip file, folder, or GitHub URL to re-import this skill.",
                },
            )

    draft = await _fetch_draft_from_payload(
        session, config, payload, user_id=user.id, action="reimport"
    )
    next_desc = draft.description if draft.description else skill.description
    try:
        canonical_content = render_skill_markdown(
            skill.slug,
            next_desc,
            draft.content,
            fallback_to_frontmatter=not bool(draft.description),
        )
        validate_skill_content(canonical_content)
        validate_skill_total_bytes(canonical_content, draft.files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    bundle_sha = skill_bundle_sha256(canonical_content, draft.files)
    current_sha = skill_bundle_sha256(bundle.content, bundle.files)
    preview_sha = hashlib.sha256(f"{current_sha}:{bundle_sha}".encode()).hexdigest()
    preview_files = _preview_files_out(canonical_content, draft.files)
    diff = compute_skill_diff(
        bundle.content, bundle.files, canonical_content, draft.files
    )
    edited_since_import = _is_edited_since_import(bundle)
    renamed_from = (
        draft.original_frontmatter_name
        if draft.original_frontmatter_name and draft.slug != skill.slug
        else None
    )
    skipped_out = [
        SkippedImportFileOut(path=item.path, reason=item.reason)
        for item in draft.skipped_files
    ]
    diff_out = SkillDiffOut(
        changed=diff.changed, added=diff.added, removed=diff.removed
    )
    if not payload.confirm:
        return SkillReimportResponse(
            status="confirmation_required",
            diff=diff_out,
            edited_since_import=edited_since_import,
            renamed_from=renamed_from,
            files=preview_files,
            skipped_files=skipped_out,
            source_url=draft.source_url,
            source_kind=draft.source_kind,
            preview_sha256=preview_sha,
            skill=None,
        )

    if not payload.preview_sha256:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "preview_required",
                "message": "Preview the re-import before confirming.",
            },
        )
    if payload.preview_sha256 != preview_sha:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "preview_changed",
                "message": "The skill or source changed after the preview. Review the updated preview before confirming.",
            },
        )

    verdict = await _run_skill_trust_or_422(
        trust_client,
        session_factory,
        tenant_id=require_tenant_id(),
        target_id=skill.id,
        slug=skill.slug,
        title=skill.title,
        description=next_desc,
        content=canonical_content,
        files=draft.files,
    )
    # Re-lock and re-verify the skill after Trust finishes so a concurrent edit
    # or delete during the Trust check returns 409/404 instead of overwriting or 500.
    latest_bundle = await store.get_bundle(session, skill.id, for_update=True)
    if latest_bundle is None or latest_bundle.skill.owner_id != user.id:
        raise HTTPException(status_code=404, detail="Skill not found")
    latest_current_sha = skill_bundle_sha256(latest_bundle.content, latest_bundle.files)
    latest_preview_sha = hashlib.sha256(
        f"{latest_current_sha}:{bundle_sha}".encode()
    ).hexdigest()
    if payload.preview_sha256 != latest_preview_sha:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "preview_changed",
                "message": "The skill or source changed after the preview. Review the updated preview before confirming.",
            },
        )
    reimport_trust_sha = (
        skill_trust_content_sha256(
            slug=skill.slug,
            title=skill.title,
            description=next_desc,
            bundle_sha256=bundle_sha,
        )
        if verdict.status is not None
        else None
    )
    updated = await store.update_fields(
        session,
        skill.id,
        description=next_desc,
        content=canonical_content,
        files=draft.files,
        source_url=draft.source_url,
        source_kind=draft.source_kind,
        imported_content_sha256=bundle_sha,
        imported_at=datetime.now(UTC),
        trust_status=verdict.status,
        trust_note=verdict.note,
        trust_checked_sha256=reimport_trust_sha,
        saved_by_agent_id=None,
    )
    agents = await store.list_skill_agents(session, updated.skill.id)
    revisions = await notify_agent_skills_changed(session, [a.id for a in agents])
    await session.commit()
    nudge_after_commit(revisions)
    support = await _controller_skill_support(session, [a.id for a in agents])
    usage_map = await _skill_usage_store.usage_for_skills(session, [updated.skill.id])
    usage_by_agent = await _skill_usage_store.usage_for_skill_by_agent(
        session, updated.skill.id
    )
    usage_tracked = await _agent_usage_tracked_map(session, agents)
    counted_since = await _get_usage_counted_since_iso(session_factory)
    detail = _to_detail(
        updated,
        owner_name=user.name,
        attached_agents=agents,
        skill_support=support,
        usage=usage_map.get(updated.skill.id),
        usage_by_agent=usage_by_agent,
        usage_counted_since=counted_since,
        usage_tracked_by_agent=usage_tracked,
    )
    return SkillReimportResponse(
        status="reimported",
        diff=diff_out,
        edited_since_import=False,
        renamed_from=renamed_from,
        files=preview_files,
        skipped_files=skipped_out,
        source_url=detail.source_url,
        source_kind=draft.source_kind,
        preview_sha256=preview_sha,
        skill=detail,
    )


@router.get("/skills/{skill_id}", response_model=SkillDetail)
async def get_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> SkillDetail:
    bundle = await _require_owned_bundle(session, store, skill_id, user)
    owner = await user_store.get(session, bundle.skill.owner_id)
    agents = await store.list_skill_agents(session, bundle.skill.id)
    support = await _controller_skill_support(session, [a.id for a in agents])
    agent_names = await store.saved_by_agent_names(session, [bundle.skill])
    usage_map = await _skill_usage_store.usage_for_skills(session, [bundle.skill.id])
    usage_by_agent = await _skill_usage_store.usage_for_skill_by_agent(
        session, bundle.skill.id
    )
    usage_tracked = await _agent_usage_tracked_map(session, agents)
    counted_since = await _get_usage_counted_since_iso(session_factory)
    return _to_detail(
        bundle,
        owner_name=owner.name if owner else None,
        attached_agents=agents,
        skill_support=support,
        saved_by_agent_name=(
            agent_names.get(bundle.skill.saved_by_agent_id)
            if bundle.skill.saved_by_agent_id is not None
            else None
        ),
        usage=usage_map.get(bundle.skill.id),
        usage_by_agent=usage_by_agent,
        usage_counted_since=counted_since,
        usage_tracked_by_agent=usage_tracked,
    )


@router.patch("/skills/{skill_id}", response_model=SkillDetail)
async def update_skill(
    skill_id: str,
    body: SkillUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    trust_client: Annotated[TrustClient, Depends(get_trust_client)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> SkillDetail:
    bundle = await _require_owned_bundle(session, store, skill_id, user)
    skill = bundle.skill

    effective_slug = body.slug
    if effective_slug is None and body.content is not None:
        fm_name = extract_frontmatter_name(body.content)
        if fm_name:
            try:
                effective_slug = validate_skill_name(fm_name)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    next_slug = effective_slug if effective_slug is not None else skill.slug

    effective_desc = body.description
    if effective_desc is None and body.content is not None:
        fm_desc = extract_frontmatter_description(body.content)
        if fm_desc:
            try:
                effective_desc = validate_skill_description(fm_desc)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    next_desc = effective_desc if effective_desc is not None else skill.description

    raw_content = body.content if body.content is not None else bundle.content
    content_changed = (
        body.content is not None
        or effective_slug is not None
        or effective_desc is not None
    )
    try:
        next_content = (
            render_skill_markdown(
                next_slug,
                next_desc,
                raw_content,
                fallback_to_frontmatter=body.description is None,
            )
            if content_changed
            else bundle.content
        )
        next_files = (
            validate_skill_files_for_update(body.files, bundle.files)
            if body.files is not None
            else dict(bundle.files)
        )
        validate_skill_content(next_content)
        validate_skill_total_bytes(next_content, next_files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if next_slug != skill.slug:
        clash = await store.get_by_owner_slug(session, user.id, next_slug)
        if clash is not None and clash.id != skill.id:
            raise HTTPException(
                status_code=409,
                detail=f"You already have a skill named '{next_slug}'",
            )
        attached_agents = await store.list_skill_agents(session, skill.id)
        for attached_agent in attached_agents:
            def_row = await _definition_store.get_for_agent(
                session, require_tenant_id(), attached_agent.id
            )
            if def_row is not None and any(
                isinstance(s, dict) and s.get("name") == next_slug
                for s in (def_row.definition.get("skills") or [])
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Agent '{attached_agent.name}' already has a built-in "
                        f"skill named '{next_slug}'"
                    ),
                )
    next_title = (body.title.strip() or next_slug) if body.title is not None else None
    verdict = await _run_skill_trust_or_422(
        trust_client,
        session_factory,
        tenant_id=require_tenant_id(),
        target_id=skill.id,
        slug=next_slug,
        title=next_title if next_title is not None else skill.title,
        description=next_desc,
        content=next_content,
        files=next_files,
    )
    effective_title = next_title if next_title is not None else skill.title
    anything_changed = (
        next_slug != skill.slug
        or effective_title != skill.title
        or next_desc != skill.description
        or next_content != bundle.content
        or next_files != bundle.files
    )
    update_trust_sha = (
        skill_trust_content_sha256(
            slug=next_slug,
            title=effective_title,
            description=next_desc,
            bundle_sha256=skill_bundle_sha256(next_content, next_files),
        )
        if verdict.status is not None
        else None
    )
    try:
        updated = await store.update_fields(
            session,
            skill.id,
            slug=next_slug if next_slug != skill.slug else None,
            title=next_title,
            description=next_desc if next_desc != skill.description else None,
            content=next_content if content_changed else None,
            files=next_files if body.files is not None else None,
            trust_status=verdict.status,
            trust_note=verdict.note,
            trust_checked_sha256=update_trust_sha,
            saved_by_agent_id=None if anything_changed else skill.saved_by_agent_id,
        )
        agents = await store.list_skill_agents(session, updated.skill.id)
        revisions = await notify_agent_skills_changed(session, [a.id for a in agents])
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if _is_duplicate_slug_error(exc):
            raise HTTPException(
                status_code=409,
                detail=f"You already have a skill named '{next_slug}'",
            ) from exc
        raise
    nudge_after_commit(revisions)
    support = await _controller_skill_support(session, [a.id for a in agents])
    saved_by_names = await store.saved_by_agent_names(session, [updated.skill])
    usage_map = await _skill_usage_store.usage_for_skills(session, [updated.skill.id])
    usage_by_agent = await _skill_usage_store.usage_for_skill_by_agent(
        session, updated.skill.id
    )
    usage_tracked = await _agent_usage_tracked_map(session, agents)
    counted_since = await _get_usage_counted_since_iso(session_factory)
    return _to_detail(
        updated,
        owner_name=user.name,
        attached_agents=agents,
        skill_support=support,
        saved_by_agent_name=(
            saved_by_names.get(updated.skill.saved_by_agent_id)
            if updated.skill.saved_by_agent_id
            else None
        ),
        usage=usage_map.get(updated.skill.id),
        usage_by_agent=usage_by_agent,
        usage_counted_since=counted_since,
        usage_tracked_by_agent=usage_tracked,
    )


@router.delete("/skills/{skill_id}", status_code=204)
async def delete_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> Response:
    skill = await _require_owned_skill(session, store, skill_id, user)
    affected_agent_ids = await store.delete(session, skill.id)
    revisions = await notify_agent_skills_changed(session, affected_agent_ids)
    await session.commit()
    nudge_after_commit(revisions)
    return Response(status_code=204)


@router.get("/agents/{agent_id}/skills", response_model=list[SkillSummary])
async def list_agent_skills(
    agent_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> list[SkillSummary]:
    agent = await _require_owned_agent(session, agent_store, agent_id, user)
    skills = await store.list_agent_skills(session, agent_id)
    ids = [s.id for s in skills]
    counts = await store.attached_agent_counts(session, ids)
    file_counts = await store.file_counts(session, ids)
    bundle_hashes = await store.bundle_hashes(session, ids)
    agent_names = await store.saved_by_agent_names(session, skills)
    usage_by_skill = await _skill_usage_store.usage_for_agent_skills(
        session, agent_id, ids
    )
    attached_at_map = await store.agent_skill_attached_at(session, agent_id, ids)
    tracked_map = await _agent_usage_tracked_map(session, [agent])
    tracked = tracked_map.get(agent.id, True)
    counted_since = await _get_usage_counted_since_iso(session_factory)
    return [
        _to_summary(
            s,
            owner_name=user.name if s.owner_id == user.id else None,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
            bundle_sha256=bundle_hashes.get(s.id),
            saved_by_agent_name=(
                agent_names.get(s.saved_by_agent_id)
                if s.saved_by_agent_id is not None
                else None
            ),
            usage=usage_by_skill.get(s.id),
            usage_counted_since=counted_since,
            usage_tracked=tracked,
            attached_at=attached_at_map.get(s.id),
        )
        for s in skills
    ]


@router.post(
    "/agents/{agent_id}/skills/{skill_id}",
    response_model=SkillSummary,
    status_code=201,
)
async def attach_skill_to_agent(
    agent_id: str,
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession] | None, Depends(get_session_factory)
    ] = None,
) -> SkillSummary:
    agent = await _require_owned_agent(session, agent_store, agent_id, user)
    skill = await _require_owned_skill(session, store, skill_id, user)
    existing = await store.list_agent_skills(session, agent_id)
    already = any(s.id == skill.id for s in existing)
    if not already:
        def_row = await _definition_store.get_for_agent(
            session, require_tenant_id(), agent_id
        )
        system_names = (
            {
                str(s.get("name") or "")
                for s in (def_row.definition.get("skills") or [])
                if isinstance(s, dict) and s.get("name")
            }
            if def_row is not None
            else set()
        )
        if skill.slug in system_names:
            raise HTTPException(
                status_code=409,
                detail=f"This agent already has a built-in skill named '{skill.slug}'",
            )
        combined_names = system_names | {s.slug for s in existing} | {skill.slug}
        if len(combined_names) > MAX_SKILLS:
            raise HTTPException(
                status_code=422,
                detail=f"An agent can have at most {MAX_SKILLS} skills total (including built-in template skills)",
            )
    added = await store.attach_to_agent(session, agent_id, skill.id)
    revisions = await notify_agent_skills_changed(session, [agent_id]) if added else {}
    await session.commit()
    nudge_after_commit(revisions)
    counts = await store.attached_agent_counts(session, [skill.id])
    file_counts = await store.file_counts(session, [skill.id])
    bundle_hashes = await store.bundle_hashes(session, [skill.id])
    agent_names = await store.saved_by_agent_names(session, [skill])
    usage_by_skill = await _skill_usage_store.usage_for_agent_skills(
        session, agent_id, [skill.id]
    )
    attached_at_map = await store.agent_skill_attached_at(session, agent_id, [skill.id])
    tracked_map = await _agent_usage_tracked_map(session, [agent])
    tracked = tracked_map.get(agent.id, True)
    counted_since = await _get_usage_counted_since_iso(session_factory)
    return _to_summary(
        skill,
        owner_name=user.name,
        attached_agents_count=counts.get(skill.id, 0),
        file_count=file_counts.get(skill.id, 1),
        bundle_sha256=bundle_hashes.get(skill.id),
        saved_by_agent_name=(
            agent_names.get(skill.saved_by_agent_id)
            if skill.saved_by_agent_id is not None
            else None
        ),
        usage=usage_by_skill.get(skill.id),
        usage_counted_since=counted_since,
        usage_tracked=tracked,
        attached_at=attached_at_map.get(skill.id),
    )


@router.delete("/agents/{agent_id}/skills/{skill_id}", status_code=204)
async def detach_skill_from_agent(
    agent_id: str,
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> Response:
    await _require_owned_agent(session, agent_store, agent_id, user)
    removed = await store.detach_from_agent(session, agent_id, skill_id)
    revisions = (
        await notify_agent_skills_changed(session, [agent_id]) if removed else {}
    )
    await session.commit()
    nudge_after_commit(revisions)
    return Response(status_code=204)

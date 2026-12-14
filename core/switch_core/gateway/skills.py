"""Gateway REST routes for MVP Library skills and agent attachments."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import UploadFile

from switch_core.config import SwitchConfig
from switch_core.db.audit import (
    AuditAction,
    OrganizationAuditAction,
    record_audit_event,
    record_organization_audit_event,
)
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentDefinition,
    Organization,
    Skill,
    Tenant,
    User,
    agent_user_skills,
    require_tenant_id,
)
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.skill_store import SkillBundle, SkillStore
from switch_core.db.stores.skill_usage_store import (
    SkillUsageStore,
    SkillUsageSummary,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.feature_flags import SKILLS_GITHUB_IMPORT
from switch_core.gateway.auth import get_current_user, require_tenant_admin
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_config,
    get_organization_store,
    get_session,
    get_session_factory,
    get_user_store,
)
from switch_core.gateway.organizations import require_organization_admin
from switch_core.outbound import OutboundPolicy
from switch_core.providers.registry import (
    tracked_skill_providers,
    tracked_skill_runtimes,
)
from switch_core.skill_import import (
    MAX_FOLDER_UPLOAD_BYTES,
    MAX_IMPORT_DOWNLOAD_BYTES,
    ImportedSkillBundle,
    SkillImportError,
    extract_folder_upload,
    import_from_github,
    import_from_zip,
)
from switch_core.skill_validation import (
    compute_skill_bundle_sha256,
    extract_frontmatter_description,
    extract_frontmatter_name,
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
)
from switch_core.skills_service import (
    SkillsChangeNotifier as SkillsChangeNotifier,
)
from switch_core.skills_service import (
    notify_agent_skills_changed as _notify_agent_skills_changed,
)
from switch_core.skills_service import (
    nudge_after_commit as _nudge_after_commit,
)
from switch_core.skills_service import (
    set_skills_change_notifier as set_skills_change_notifier,
)
from switch_core.telemetry.snapshot import normalise_known_agent_type
from switch_core.trust.skills import (
    SkillTrustBlockedError,
    check_skill_bundle_trust,
)

router = APIRouter()
_skill_store = SkillStore()
_usage_store = SkillUsageStore()
_definition_store = AgentDefinitionStore()


def get_skill_store() -> SkillStore:
    return _skill_store


_ISOLATED_SKILLS_FEATURE = "skills.isolated"
# Allowlist of providers and runtimes whose skill loads are counted server-side
# (native Claude/OpenCode activity or `read_skill` index). Derived directly from
# `providers/registry.py`, held in lockstep with `host/shared-config.ts`.
_TRACKED_SKILL_PROVIDERS = tracked_skill_providers()
_TRACKED_SKILL_RUNTIMES = tracked_skill_runtimes()


def _is_agent_usage_tracked(provider: str, metadata: dict | None) -> bool:
    if provider:
        return provider in _TRACKED_SKILL_PROVIDERS
    return normalise_known_agent_type(metadata) in _TRACKED_SKILL_RUNTIMES


class SkillAttachedAgent(BaseModel):
    id: str
    name: str
    display_name: str | None = None
    controller_supports_skills: bool | None = None
    agent_usage_30d_count: int = 0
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
    usage_30d_count: int = 0
    last_used_at: str | None = None
    has_tracked_agents: bool = False
    agent_usage_30d_count: int | None = None
    agent_last_used_at: str | None = None
    usage_tracked: bool | None = None
    attached_at: str | None = None
    created_at: str
    updated_at: str


class SkillDetail(SkillSummary):
    content: str
    files: dict[str, str] = Field(default_factory=dict)
    attached_agents: list[SkillAttachedAgent] = Field(default_factory=list)
    edited_since_import: bool = False


class WorkspaceSkillsSettingsResponse(BaseModel):
    github_import_enabled: bool
    workspace_github_import_enabled: bool
    org_github_import_enabled: bool
    server_flag_enabled: bool
    organization_name: str | None = None


class OrganizationSkillsSettingsResponse(BaseModel):
    github_import_enabled: bool
    server_flag_enabled: bool
    organization_name: str


class SkillsGitHubImportToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    github_import_enabled: bool


class SkillImportSkippedFile(BaseModel):
    path: str
    reason: str


class SkillImportPreviewFile(BaseModel):
    path: str
    size_bytes: int


class SkillReimportDiff(BaseModel):
    changed: int
    added: int
    removed: int


class SkillImportConfirmationResponse(BaseModel):
    requires_confirmation: bool = True
    slug: str
    suggested_slug: str
    existing_skill_id: str | None = None
    title: str
    description: str
    source_url: str | None = None
    source_kind: str
    files: list[SkillImportPreviewFile]
    total_size_bytes: int
    skipped_files: list[SkillImportSkippedFile] = Field(default_factory=list)


class SkillReimportConfirmationResponse(BaseModel):
    requires_confirmation: bool = True
    skill_id: str
    slug: str
    title: str
    source_url: str | None = None
    source_kind: str
    file_count: int
    total_size_bytes: int
    files: list[SkillImportPreviewFile]
    diff: SkillReimportDiff
    skipped_files: list[SkillImportSkippedFile] = Field(default_factory=list)
    renamed_from: str | None = None
    edited_since_import: bool = False
    description_preserved: bool = False
    attached_agents: list[SkillAttachedAgent] = Field(default_factory=list)


class SkillReimportResultResponse(SkillDetail):
    diff: SkillReimportDiff
    renamed_from: str | None = None
    skipped_files: list[SkillImportSkippedFile] = Field(default_factory=list)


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
        return validate_skill_files(v) or {}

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

    @field_validator("files")
    @classmethod
    def _files_ok(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        # Allowlist is checked in update_skill against already-stored paths so
        # legacy files (e.g. scripts/run.py) can still be saved unchanged.
        return validate_skill_files(v, enforce_allowlist=False)


async def _saved_by_agent_names(
    session: AsyncSession, skills: list[Skill]
) -> dict[str, str]:
    """Batch-resolve display names for `saved_by_agent_id` values."""
    agent_ids = sorted({s.saved_by_agent_id for s in skills if s.saved_by_agent_id})
    if not agent_ids:
        return {}
    tenant_id = require_tenant_id()
    rows = (
        await session.execute(
            select(Agent.id, Agent.display_name, Agent.name).where(
                Agent.tenant_id == tenant_id,
                Agent.id.in_(agent_ids),
            )
        )
    ).all()
    return {aid: (display or name) for aid, display, name in rows}


def _to_summary(
    skill: Skill,
    *,
    owner_name: str | None,
    attached_agents_count: int,
    file_count: int,
    saved_by_agent_name: str | None = None,
    usage: SkillUsageSummary | None = None,
    has_tracked_agents: bool = False,
    agent_usage: SkillUsageSummary | None = None,
    usage_tracked: bool | None = None,
    attached_at: datetime | None = None,
) -> SkillSummary:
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
        imported_at=str(skill.imported_at) if skill.imported_at is not None else None,
        trust_status=skill.trust_status,
        trust_note=skill.trust_note,
        saved_by_agent_id=skill.saved_by_agent_id,
        saved_by_agent_name=saved_by_agent_name,
        template_id=skill.template_id,
        template_update_available=bool(skill.template_update_available),
        usage_30d_count=usage.usage_30d_count if usage is not None else 0,
        last_used_at=(
            usage.last_used_at.isoformat()
            if usage is not None and usage.last_used_at is not None
            else None
        ),
        has_tracked_agents=has_tracked_agents,
        agent_usage_30d_count=(
            agent_usage.usage_30d_count if agent_usage is not None else None
        ),
        agent_last_used_at=(
            agent_usage.last_used_at.isoformat()
            if agent_usage is not None and agent_usage.last_used_at is not None
            else None
        ),
        usage_tracked=usage_tracked,
        attached_at=attached_at.isoformat() if attached_at is not None else None,
        created_at=str(skill.created_at),
        updated_at=str(skill.updated_at),
    )


async def _agent_usage_tracked(
    session: AsyncSession, agents: list[Agent]
) -> dict[str, bool]:
    """Return whether skill loads are counted for each agent (allowlist)."""
    if not agents:
        return {}
    tenant_id = require_tenant_id()
    agent_ids = [a.id for a in agents]
    rows = (
        await session.execute(
            select(
                AgentDefinition.agent_id,
                AgentDefinition.definition["provider"].astext,
            ).where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id.in_(agent_ids),
            )
        )
    ).all()
    provider_by_agent = {
        aid: (prov or "").strip() for aid, prov in rows if isinstance(prov, str)
    }
    return {
        agent.id: _is_agent_usage_tracked(
            provider_by_agent.get(agent.id, ""),
            agent.metadata_ if isinstance(agent.metadata_, dict) else None,
        )
        for agent in agents
    }


async def _skills_have_tracked_agents(
    session: AsyncSession, skill_ids: list[str]
) -> dict[str, bool]:
    """Batch-check whether each skill has at least one usage-tracked attached agent."""
    if not skill_ids:
        return {}
    tenant_id = require_tenant_id()
    rows = (
        await session.execute(
            select(
                agent_user_skills.c.skill_id,
                Agent.metadata_,
                AgentDefinition.definition["provider"].astext,
            )
            .join(
                Agent,
                (Agent.id == agent_user_skills.c.agent_id)
                & (Agent.tenant_id == agent_user_skills.c.tenant_id),
            )
            .outerjoin(
                AgentDefinition,
                (AgentDefinition.agent_id == Agent.id)
                & (AgentDefinition.tenant_id == Agent.tenant_id),
            )
            .where(
                agent_user_skills.c.tenant_id == tenant_id,
                agent_user_skills.c.skill_id.in_(skill_ids),
            )
        )
    ).all()
    result: dict[str, bool] = {}
    for skill_id, metadata, raw_provider in rows:
        if result.get(skill_id):
            continue
        provider = raw_provider.strip() if isinstance(raw_provider, str) else ""
        if _is_agent_usage_tracked(
            provider, metadata if isinstance(metadata, dict) else None
        ):
            result[skill_id] = True
    return result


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
    imported_hash = bundle.skill.imported_content_sha256
    if not imported_hash:
        return False
    return compute_skill_bundle_sha256(bundle.content, bundle.files) != imported_hash


def _to_detail(
    bundle: SkillBundle,
    *,
    owner_name: str | None,
    attached_agents: list[Agent],
    skill_support: dict[str, bool] | None = None,
    saved_by_agent_name: str | None = None,
    usage: SkillUsageSummary | None = None,
    agent_usage: dict[str, SkillUsageSummary] | None = None,
    agent_usage_tracked: dict[str, bool] | None = None,
) -> SkillDetail:
    skill = bundle.skill
    support = skill_support or {}
    per_agent = agent_usage or {}
    tracked = agent_usage_tracked or {}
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
        imported_at=str(skill.imported_at) if skill.imported_at is not None else None,
        trust_status=skill.trust_status,
        trust_note=skill.trust_note,
        saved_by_agent_id=skill.saved_by_agent_id,
        saved_by_agent_name=saved_by_agent_name,
        template_id=skill.template_id,
        template_update_available=bool(skill.template_update_available),
        usage_30d_count=usage.usage_30d_count if usage is not None else 0,
        last_used_at=(
            usage.last_used_at.isoformat()
            if usage is not None and usage.last_used_at is not None
            else None
        ),
        has_tracked_agents=any(tracked.get(a.id, False) for a in attached_agents),
        created_at=str(skill.created_at),
        updated_at=str(skill.updated_at),
        content=bundle.content,
        files=dict(bundle.files),
        edited_since_import=_is_edited_since_import(bundle),
        attached_agents=[
            SkillAttachedAgent(
                id=a.id,
                name=a.name,
                display_name=a.display_name,
                controller_supports_skills=support.get(a.id),
                agent_usage_30d_count=per_agent[a.id].usage_30d_count
                if a.id in per_agent
                else 0,
                last_used_at=(
                    ts.isoformat()
                    if (
                        (summary := per_agent.get(a.id)) is not None
                        and (ts := summary.last_used_at) is not None
                    )
                    else None
                ),
                usage_tracked=tracked.get(a.id, False),
            )
            for a in attached_agents
        ],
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


def _raise_trust_blocked(exc: SkillTrustBlockedError) -> None:
    raise HTTPException(
        status_code=422,
        detail={
            "error_code": "trust_blocked",
            "message": exc.message,
            "file_path": exc.file_path,
            "reason": exc.reason,
        },
    ) from exc


def _raise_import_error(exc: SkillImportError) -> None:
    if exc.candidate_paths is not None:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "error_code": exc.error_code,
                "message": exc.message,
                "candidate_paths": exc.candidate_paths,
            },
        ) from exc
    raise HTTPException(
        status_code=exc.status_code,
        detail={"error_code": exc.error_code, "message": exc.message},
    ) from exc


async def _load_github_import_gates(
    session: AsyncSession, config: SwitchConfig
) -> tuple[bool, bool, bool, str | None, Tenant, Organization | None]:
    tenant_id = require_tenant_id()
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    org: Organization | None = None
    if tenant.organization_id is not None:
        org = await session.get(Organization, tenant.organization_id)
    server_flag = bool(config.feature_flags.get(SKILLS_GITHUB_IMPORT, False))
    org_enabled = True if org is None else bool(org.skills_github_import_enabled)
    workspace_enabled = bool(tenant.skills_github_import_enabled)
    org_name = org.name if org is not None else None
    return server_flag, org_enabled, workspace_enabled, org_name, tenant, org


async def _require_github_import_allowed(
    session: AsyncSession, config: SwitchConfig
) -> None:
    (
        server_flag,
        org_enabled,
        workspace_enabled,
        _,
        _,
        _,
    ) = await _load_github_import_gates(session, config)
    if not server_flag:
        raise HTTPException(
            status_code=403,
            detail="Importing skills from GitHub is not enabled on this server.",
        )
    if not org_enabled:
        raise HTTPException(
            status_code=403,
            detail="Importing from GitHub is turned off for your organization.",
        )
    if not workspace_enabled:
        raise HTTPException(
            status_code=403,
            detail="Importing from GitHub is turned off for this workspace.",
        )


def _compute_reimport_diff(
    existing_content: str,
    existing_files: dict[str, str],
    new_content: str,
    new_files: dict[str, str],
) -> SkillReimportDiff:
    old_map: dict[str, str] = {"SKILL.md": existing_content, **existing_files}
    new_map: dict[str, str] = {"SKILL.md": new_content, **new_files}
    changed = 0
    added = 0
    removed = 0
    for path, text in new_map.items():
        if path not in old_map:
            added += 1
        elif old_map[path] != text:
            changed += 1
    for path in old_map:
        if path not in new_map:
            removed += 1
    return SkillReimportDiff(changed=changed, added=added, removed=removed)


def _preview_files(
    content: str, files: dict[str, str]
) -> tuple[list[SkillImportPreviewFile], int]:
    entries = [
        SkillImportPreviewFile(path="SKILL.md", size_bytes=len(content.encode("utf-8")))
    ]
    for path, text in sorted(files.items()):
        entries.append(
            SkillImportPreviewFile(path=path, size_bytes=len(text.encode("utf-8")))
        )
    total = sum(e.size_bytes for e in entries)
    return entries, total


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return False


async def _read_upload_bounded(upload: UploadFile, limit: int, err_msg: str) -> bytes:
    buf = bytearray()
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            raise SkillImportError(
                err_msg, status_code=400, error_code="archive_too_large"
            )
    return bytes(buf)


async def _parse_import_request(
    request: Request,
    session: AsyncSession,
    config: SwitchConfig,
) -> tuple[
    ImportedSkillBundle,
    dict[str, Any],
]:
    """Parse JSON (GitHub URL) or multipart (zip or folder) import payload.

    Enforces all three GitHub gates whenever the request fetches a GitHub URL.
    """
    content_type = (request.headers.get("content-type") or "").lower()
    if content_type.startswith("application/json"):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        raw_url = str(payload.get("url") or "").strip()
        if not raw_url:
            raise HTTPException(status_code=400, detail="GitHub URL is required")
        await _require_github_import_allowed(session, config)
        # Release any open read transaction before making an outbound GitHub fetch.
        await session.commit()
        policy = OutboundPolicy.parse(config.outbound_allowed_private_hosts)
        try:
            bundle = await import_from_github(raw_url, outbound_policy=policy)
        except SkillImportError as exc:
            _raise_import_error(exc)
        return bundle, payload

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        raw_locally_skipped = form.get("locally_skipped")
        locally_skipped: list[SkillImportSkippedFile] = []
        if isinstance(raw_locally_skipped, str) and raw_locally_skipped.strip():
            try:
                parsed_skipped = json.loads(raw_locally_skipped)
                if isinstance(parsed_skipped, list):
                    for item in parsed_skipped[:200]:
                        if (
                            isinstance(item, dict)
                            and isinstance(item.get("path"), str)
                            and isinstance(item.get("reason"), str)
                        ):
                            locally_skipped.append(
                                SkillImportSkippedFile(
                                    path=item["path"][:300],
                                    reason=item["reason"][:200],
                                )
                            )
            except (ValueError, TypeError):
                pass
        opts: dict[str, Any] = {
            "confirm_skipped": _parse_bool_flag(form.get("confirm_skipped")),
            "confirm": _parse_bool_flag(form.get("confirm")),
            "preview": _parse_bool_flag(form.get("preview")),
            "title": str(form.get("title") or "").strip() or None,
            "slug": str(form.get("slug") or "").strip() or None,
            "locally_skipped": locally_skipped,
        }
        zip_item = form.get("file")
        if isinstance(zip_item, UploadFile):
            try:
                raw_zip = await _read_upload_bounded(
                    zip_item,
                    MAX_IMPORT_DOWNLOAD_BYTES,
                    "That zip is too big to upload (more than 25 MB, or more than 5,000 files).",
                )
                fname = (zip_item.filename or "imported-skill").rsplit(".", 1)[0]
                bundle = await import_from_zip(raw_zip, fallback_name=fname)
            except SkillImportError as exc:
                _raise_import_error(exc)
            return bundle, opts

        upload_files = [
            item for item in form.getlist("files") if isinstance(item, UploadFile)
        ]
        raw_paths = [str(p) for p in form.getlist("paths")]
        if upload_files or locally_skipped:
            entries: list[tuple[str, bytes]] = []
            total_bytes = 0
            try:
                for idx, upload in enumerate(upload_files):
                    rel = (
                        raw_paths[idx]
                        if idx < len(raw_paths) and raw_paths[idx]
                        else (upload.filename or "")
                    )
                    remaining = MAX_FOLDER_UPLOAD_BYTES - total_bytes
                    data = await _read_upload_bounded(
                        upload,
                        remaining,
                        "That folder is too big to upload (more than 512 KB of skill files).",
                    )
                    total_bytes += len(data)
                    entries.append((rel, data))
                folder_name = (
                    str(form.get("folder_name") or "").strip() or "imported-skill"
                )
                bundle = extract_folder_upload(entries, fallback_name=folder_name)
            except SkillImportError as exc:
                _raise_import_error(exc)
            return bundle, opts

        raise HTTPException(
            status_code=400,
            detail="Upload a .zip file, a folder, or provide a GitHub URL.",
        )

    raise HTTPException(
        status_code=415,
        detail="Expected application/json or multipart/form-data",
    )


async def _find_available_slug(
    session: AsyncSession, store: SkillStore, owner_id: str, base_slug: str
) -> tuple[str, str | None]:
    """Return ``(suggested_slug, existing_skill_id_if_taken)``."""
    existing = await store.get_by_owner_slug(session, owner_id, base_slug)
    if existing is None:
        return base_slug, None
    for n in range(2, 100):
        candidate = f"{base_slug[:58]}-{n}"
        if await store.get_by_owner_slug(session, owner_id, candidate) is None:
            return candidate, existing.id
    return f"{base_slug[:54]}-copy", existing.id


@router.get("/skills/settings", response_model=WorkspaceSkillsSettingsResponse)
async def get_workspace_skills_settings(
    _user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> WorkspaceSkillsSettingsResponse:
    (
        server_flag,
        org_enabled,
        workspace_enabled,
        org_name,
        _tenant,
        _org,
    ) = await _load_github_import_gates(session, config)
    return WorkspaceSkillsSettingsResponse(
        github_import_enabled=server_flag and org_enabled and workspace_enabled,
        workspace_github_import_enabled=workspace_enabled,
        org_github_import_enabled=org_enabled,
        server_flag_enabled=server_flag,
        organization_name=org_name,
    )


@router.patch("/skills/settings", response_model=WorkspaceSkillsSettingsResponse)
async def update_workspace_skills_settings(
    body: SkillsGitHubImportToggleRequest,
    user: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> WorkspaceSkillsSettingsResponse:
    (
        server_flag,
        org_enabled,
        _,
        org_name,
        tenant,
        _,
    ) = await _load_github_import_gates(session, config)
    if body.github_import_enabled and not org_enabled:
        raise HTTPException(
            status_code=403,
            detail="Importing from GitHub is turned off for your organization.",
        )
    previous = bool(tenant.skills_github_import_enabled)
    tenant.skills_github_import_enabled = body.github_import_enabled
    await record_audit_event(
        session,
        tenant_id=tenant.id,
        actor_user_id=user.id,
        action=AuditAction.WORKSPACE_SKILLS_GITHUB_IMPORT_CHANGED,
        target_type="tenant",
        target_id=tenant.id,
        details={
            "previous": previous,
            "github_import_enabled": body.github_import_enabled,
        },
    )
    await session.commit()
    return WorkspaceSkillsSettingsResponse(
        github_import_enabled=server_flag
        and org_enabled
        and body.github_import_enabled,
        workspace_github_import_enabled=body.github_import_enabled,
        org_github_import_enabled=org_enabled,
        server_flag_enabled=server_flag,
        organization_name=org_name,
    )


@router.get(
    "/organizations/current/skills-settings",
    response_model=OrganizationSkillsSettingsResponse,
)
async def get_organization_skills_settings(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> OrganizationSkillsSettingsResponse:
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    org = await session.get(Organization, access.organization_id)
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    server_flag = bool(config.feature_flags.get(SKILLS_GITHUB_IMPORT, False))
    return OrganizationSkillsSettingsResponse(
        github_import_enabled=bool(org.skills_github_import_enabled),
        server_flag_enabled=server_flag,
        organization_name=org.name,
    )


@router.patch(
    "/organizations/current/skills-settings",
    response_model=OrganizationSkillsSettingsResponse,
)
async def update_organization_skills_settings(
    body: SkillsGitHubImportToggleRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    organization_store: Annotated[OrganizationStore, Depends(get_organization_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> OrganizationSkillsSettingsResponse:
    access = await require_organization_admin(
        session, user_store, organization_store, user, operator_restores=False
    )
    org = await session.get(Organization, access.organization_id)
    if org is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    previous = bool(org.skills_github_import_enabled)
    # Never overwrite per-workspace values: turning org back on restores them.
    org.skills_github_import_enabled = body.github_import_enabled
    await record_organization_audit_event(
        session,
        organization_id=org.id,
        actor_user_id=user.id,
        action=OrganizationAuditAction.SKILLS_GITHUB_IMPORT_CHANGED,
        target_type="organization",
        target_id=org.id,
        details={
            "previous": previous,
            "github_import_enabled": body.github_import_enabled,
        },
    )
    await session.commit()
    server_flag = bool(config.feature_flags.get(SKILLS_GITHUB_IMPORT, False))
    return OrganizationSkillsSettingsResponse(
        github_import_enabled=bool(org.skills_github_import_enabled),
        server_flag_enabled=server_flag,
        organization_name=org.name,
    )


@router.post("/skills/import")
async def import_skill(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> JSONResponse:
    bundle, opts = await _parse_import_request(request, session, config)

    explicit_slug = opts.get("slug")
    if explicit_slug:
        try:
            base_slug = validate_skill_name(str(explicit_slug))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    else:
        base_slug = bundle.slug

    suggested_slug, existing_skill_id = await _find_available_slug(
        session, store, user.id, base_slug
    )
    final_title = (
        (str(opts.get("title") or "").strip()) or bundle.title or suggested_slug
    )
    preview_only = _parse_bool_flag(opts.get("preview"))
    confirm_skipped = _parse_bool_flag(opts.get("confirm_skipped"))

    final_slug = base_slug if explicit_slug else suggested_slug
    # Run full validation BEFORE returning preview so preview never passes what save refuses.
    try:
        canonical_content = render_skill_markdown(
            final_slug,
            bundle.description,
            bundle.content,
            fallback_to_frontmatter=not bool(bundle.description),
        )
        validate_skill_content(canonical_content)
        validate_skill_files(bundle.files)
        validate_skill_total_bytes(canonical_content, bundle.files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    all_skipped: list[SkillImportSkippedFile] = [
        SkillImportSkippedFile(path=s.path, reason=s.reason)
        for s in bundle.skipped_files
    ]
    seen_skipped = {s.path for s in all_skipped}
    for local_s in opts.get("locally_skipped") or []:
        if local_s.path not in seen_skipped:
            seen_skipped.add(local_s.path)
            all_skipped.append(local_s)

    if preview_only or (all_skipped and not confirm_skipped):
        preview_list, total_bytes = _preview_files(canonical_content, bundle.files)
        resp = SkillImportConfirmationResponse(
            requires_confirmation=True,
            slug=base_slug,
            suggested_slug=suggested_slug,
            existing_skill_id=existing_skill_id,
            title=final_title,
            description=bundle.description,
            source_url=bundle.source_url,
            source_kind=bundle.source_kind,
            files=preview_list,
            total_size_bytes=total_bytes,
            skipped_files=all_skipped,
        )
        return JSONResponse(status_code=200, content=resp.model_dump())

    if explicit_slug and existing_skill_id is not None:
        raise HTTPException(
            status_code=409,
            detail=f"You already have a skill named '{final_slug}'",
        )

    tenant_id = require_tenant_id()
    owner_id = user.id
    owner_name = user.name
    # Close read transaction before calling Switch Trust.
    await session.commit()
    try:
        trust = await check_skill_bundle_trust(
            sessions=session_factory,
            tenant_id=tenant_id,
            slug=final_slug,
            title=final_title,
            description=bundle.description,
            content=canonical_content,
            files=bundle.files,
        )
    except SkillTrustBlockedError as exc:
        _raise_trust_blocked(exc)

    imported_sha = compute_skill_bundle_sha256(canonical_content, bundle.files)
    skill = Skill(
        tenant_id=tenant_id,
        slug=final_slug,
        title=final_title,
        description=bundle.description,
        owner_id=owner_id,
        source_url=bundle.source_url,
        source_kind=bundle.source_kind,
        imported_content_sha256=imported_sha,
        imported_at=datetime.now(UTC),
        trust_status=trust.status,
        trust_note=trust.note,
    )
    try:
        created = await store.create_with_files(
            session, skill, content=canonical_content, files=bundle.files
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
    detail = _to_detail(created, owner_name=owner_name, attached_agents=[])
    return JSONResponse(status_code=201, content=detail.model_dump())


@router.post("/skills/{skill_id}/reimport")
async def reimport_skill(
    skill_id: str,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> JSONResponse:
    existing_bundle = await _require_owned_bundle(session, store, skill_id, user)
    existing_skill = existing_bundle.skill
    # End the ownership-check read transaction before reading the upload body or fetching GitHub.
    await session.commit()

    # Gate on what the request fetches (zip/folder over a GitHub skill stays allowed).
    imported, opts = await _parse_import_request(request, session, config)
    confirm = _parse_bool_flag(opts.get("confirm"))

    imported_fm_name = extract_frontmatter_name(imported.content)
    renamed_from = (
        imported_fm_name
        if imported_fm_name and imported_fm_name != existing_skill.slug
        else None
    )

    # Never silently blank a written description when the new SKILL.md has none.
    description_preserved = bool(
        not imported.description and existing_skill.description
    )
    effective_description = (
        imported.description if imported.description else existing_skill.description
    )

    try:
        canonical_content = render_skill_markdown(
            existing_skill.slug,
            effective_description,
            imported.content,
            fallback_to_frontmatter=not bool(effective_description),
        )
        validate_skill_content(canonical_content)
        validate_skill_files(imported.files)
        validate_skill_total_bytes(canonical_content, imported.files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    diff = _compute_reimport_diff(
        existing_bundle.content,
        existing_bundle.files,
        canonical_content,
        imported.files,
    )
    edited = _is_edited_since_import(existing_bundle)
    agents = await store.list_skill_agents(session, existing_skill.id)
    support = await _controller_skill_support(session, [a.id for a in agents])
    skipped_payload = [
        SkillImportSkippedFile(path=s.path, reason=s.reason)
        for s in imported.skipped_files
    ]
    seen_skipped = {s.path for s in skipped_payload}
    for local_s in opts.get("locally_skipped") or []:
        if local_s.path not in seen_skipped:
            seen_skipped.add(local_s.path)
            skipped_payload.append(local_s)

    if not confirm:
        preview_list, total_bytes = _preview_files(canonical_content, imported.files)
        resp = SkillReimportConfirmationResponse(
            requires_confirmation=True,
            skill_id=existing_skill.id,
            slug=existing_skill.slug,
            title=existing_skill.title,
            source_url=imported.source_url,
            source_kind=imported.source_kind,
            file_count=len(preview_list),
            total_size_bytes=total_bytes,
            files=preview_list,
            diff=diff,
            skipped_files=skipped_payload,
            renamed_from=renamed_from,
            edited_since_import=edited,
            description_preserved=description_preserved,
            attached_agents=[
                SkillAttachedAgent(
                    id=a.id,
                    name=a.name,
                    display_name=a.display_name,
                    controller_supports_skills=support.get(a.id),
                )
                for a in agents
            ],
        )
        return JSONResponse(status_code=200, content=resp.model_dump())

    tenant_id = require_tenant_id()
    # Keep the person's title on re-import; close read transaction before Trust call.
    existing_id = existing_skill.id
    existing_slug = existing_skill.slug
    kept_title = existing_skill.title
    owner_name = user.name
    await session.commit()
    try:
        trust = await check_skill_bundle_trust(
            sessions=session_factory,
            tenant_id=tenant_id,
            slug=existing_slug,
            title=kept_title,
            description=effective_description,
            content=canonical_content,
            files=imported.files,
            skill_id=existing_id,
        )
    except SkillTrustBlockedError as exc:
        _raise_trust_blocked(exc)

    imported_sha = compute_skill_bundle_sha256(canonical_content, imported.files)
    try:
        updated = await store.update_fields(
            session,
            existing_id,
            title=kept_title,
            description=effective_description,
            content=canonical_content,
            files=imported.files,
            source_url=imported.source_url,
            source_kind=imported.source_kind,
            imported_content_sha256=imported_sha,
            imported_at=datetime.now(UTC),
            trust_status=trust.status,
            trust_note=trust.note,
            saved_by_agent_id=None,
            update_source=True,
            update_trust=True,
            update_saved_by_agent=True,
        )
    except ValueError as exc:
        if "Skill not found" in str(exc):
            raise HTTPException(status_code=404, detail="Skill not found") from exc
        raise
    agents = await store.list_skill_agents(session, updated.skill.id)
    support = await _controller_skill_support(session, [a.id for a in agents])
    usage_map = await _usage_store.summarize_for_skills(session, [updated.skill.id])
    agent_usage = await _usage_store.summarize_for_skill_by_agent(
        session, updated.skill.id
    )
    tracked_map = await _agent_usage_tracked(session, agents)
    revisions = await _notify_agent_skills_changed(session, [a.id for a in agents])
    await session.commit()
    _nudge_after_commit(revisions)

    detail = _to_detail(
        updated,
        owner_name=owner_name,
        attached_agents=agents,
        skill_support=support,
        usage=usage_map.get(updated.skill.id),
        agent_usage=agent_usage,
        agent_usage_tracked=tracked_map,
    )
    result = SkillReimportResultResponse(
        **detail.model_dump(),
        diff=diff,
        renamed_from=renamed_from,
        skipped_files=skipped_payload,
    )
    return JSONResponse(status_code=200, content=result.model_dump())


@router.get("/skills", response_model=list[SkillSummary])
async def list_skills(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> list[SkillSummary]:
    skills = await store.list_for_user(session, user.id)
    ids = [s.id for s in skills]
    counts = await store.attached_agent_counts(session, ids)
    file_counts = await store.file_counts(session, ids)
    agent_names = await _saved_by_agent_names(session, skills)
    usage_map = await _usage_store.summarize_for_skills(session, ids)
    has_tracked_map = await _skills_have_tracked_agents(session, ids)
    return [
        _to_summary(
            s,
            owner_name=user.name,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
            saved_by_agent_name=agent_names.get(s.saved_by_agent_id)
            if s.saved_by_agent_id
            else None,
            usage=usage_map.get(s.id),
            has_tracked_agents=has_tracked_map.get(s.id, False),
        )
        for s in skills
    ]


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
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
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
    tenant_id = require_tenant_id()
    title = (body.title or "").strip() or body.slug
    owner_id = user.id
    owner_name = user.name
    await session.commit()
    try:
        trust = await check_skill_bundle_trust(
            sessions=session_factory,
            tenant_id=tenant_id,
            slug=body.slug,
            title=title,
            description=description,
            content=canonical_content,
            files=body.files,
        )
    except SkillTrustBlockedError as exc:
        _raise_trust_blocked(exc)
    skill = Skill(
        tenant_id=tenant_id,
        slug=body.slug,
        title=title,
        description=description,
        owner_id=owner_id,
        source_kind="manual",
        trust_status=trust.status,
        trust_note=trust.note,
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
    return _to_detail(created, owner_name=owner_name, attached_agents=[])


@router.get("/skills/{skill_id}", response_model=SkillDetail)
async def get_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
) -> SkillDetail:
    bundle = await _require_owned_bundle(session, store, skill_id, user)
    owner = await user_store.get(session, bundle.skill.owner_id)
    agents = await store.list_skill_agents(session, bundle.skill.id)
    support = await _controller_skill_support(session, [a.id for a in agents])
    agent_names = await _saved_by_agent_names(session, [bundle.skill])
    usage_map = await _usage_store.summarize_for_skills(session, [bundle.skill.id])
    agent_usage = await _usage_store.summarize_for_skill_by_agent(
        session, bundle.skill.id
    )
    tracked_map = await _agent_usage_tracked(session, agents)
    return _to_detail(
        bundle,
        owner_name=owner.name if owner else None,
        attached_agents=agents,
        skill_support=support,
        saved_by_agent_name=agent_names.get(bundle.skill.saved_by_agent_id)
        if bundle.skill.saved_by_agent_id
        else None,
        usage=usage_map.get(bundle.skill.id),
        agent_usage=agent_usage,
        agent_usage_tracked=tracked_map,
    )


@router.patch("/skills/{skill_id}", response_model=SkillDetail)
async def update_skill(
    skill_id: str,
    body: SkillUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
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
        next_files = dict(body.files) if body.files is not None else dict(bundle.files)
        if body.files is not None:
            validate_skill_files(
                next_files,
                enforce_allowlist=True,
                allowed_existing_paths=set(bundle.files.keys()),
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
    effective_title = next_title if next_title is not None else skill.title
    target_skill_id = skill.id
    prev_slug = skill.slug
    prev_desc = skill.description
    owner_name = user.name
    await session.commit()
    try:
        trust = await check_skill_bundle_trust(
            sessions=session_factory,
            tenant_id=require_tenant_id(),
            slug=next_slug,
            title=effective_title,
            description=next_desc,
            content=next_content,
            files=next_files,
            skill_id=target_skill_id,
        )
    except SkillTrustBlockedError as exc:
        _raise_trust_blocked(exc)
    try:
        updated = await store.update_fields(
            session,
            target_skill_id,
            slug=next_slug if next_slug != prev_slug else None,
            title=next_title,
            description=next_desc if next_desc != prev_desc else None,
            content=next_content if content_changed else None,
            files=body.files,
            trust_status=trust.status,
            trust_note=trust.note,
            saved_by_agent_id=None,
            update_trust=True,
            update_saved_by_agent=True,
        )
        agents = await store.list_skill_agents(session, updated.skill.id)
        revisions = await _notify_agent_skills_changed(session, [a.id for a in agents])
        await session.commit()
    except ValueError as exc:
        await session.rollback()
        if "Skill not found" in str(exc):
            raise HTTPException(status_code=404, detail="Skill not found") from exc
        raise
    except IntegrityError as exc:
        await session.rollback()
        if _is_duplicate_slug_error(exc):
            raise HTTPException(
                status_code=409,
                detail=f"You already have a skill named '{next_slug}'",
            ) from exc
        raise
    _nudge_after_commit(revisions)
    support = await _controller_skill_support(session, [a.id for a in agents])
    usage_map = await _usage_store.summarize_for_skills(session, [updated.skill.id])
    agent_usage = await _usage_store.summarize_for_skill_by_agent(
        session, updated.skill.id
    )
    tracked_map = await _agent_usage_tracked(session, agents)
    return _to_detail(
        updated,
        owner_name=owner_name,
        attached_agents=agents,
        skill_support=support,
        usage=usage_map.get(updated.skill.id),
        agent_usage=agent_usage,
        agent_usage_tracked=tracked_map,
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
    revisions = await _notify_agent_skills_changed(session, affected_agent_ids)
    await session.commit()
    _nudge_after_commit(revisions)
    return Response(status_code=204)


@router.get("/agents/{agent_id}/skills", response_model=list[SkillSummary])
async def list_agent_skills(
    agent_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> list[SkillSummary]:
    agent = await _require_owned_agent(session, agent_store, agent_id, user)
    skills = await store.list_agent_skills(session, agent_id)
    ids = [s.id for s in skills]
    counts = await store.attached_agent_counts(session, ids)
    file_counts = await store.file_counts(session, ids)
    total_usage_map = await _usage_store.summarize_for_skills(session, ids)
    agent_usage_map = await _usage_store.summarize_for_agent_skills(
        session, agent_id, ids
    )
    tracked = (await _agent_usage_tracked(session, [agent])).get(agent.id, False)
    has_tracked_map = await _skills_have_tracked_agents(session, ids)
    attached_at_map = await store.attached_at_for_agent(session, agent_id)
    return [
        _to_summary(
            s,
            owner_name=user.name if s.owner_id == user.id else None,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
            usage=total_usage_map.get(s.id),
            has_tracked_agents=has_tracked_map.get(s.id, False),
            agent_usage=agent_usage_map.get(s.id) or SkillUsageSummary(),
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
) -> SkillSummary:
    agent = await _require_owned_agent(session, agent_store, agent_id, user)
    skill = await _require_owned_skill(session, store, skill_id, user)
    try:
        added = await attach_skill_to_agent_checked(
            session,
            agent_id,
            skill,
            store=store,
            definition_store=_definition_store,
        )
    except SkillAttachConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SkillAttachLimitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    revisions = await _notify_agent_skills_changed(session, [agent_id]) if added else {}
    await session.commit()
    _nudge_after_commit(revisions)
    counts = await store.attached_agent_counts(session, [skill.id])
    file_counts = await store.file_counts(session, [skill.id])
    total_usage_map = await _usage_store.summarize_for_skills(session, [skill.id])
    agent_usage_map = await _usage_store.summarize_for_agent_skills(
        session, agent_id, [skill.id]
    )
    tracked = (await _agent_usage_tracked(session, [agent])).get(agent.id, False)
    has_tracked_map = await _skills_have_tracked_agents(session, [skill.id])
    attached_at_map = await store.attached_at_for_agent(session, agent_id)
    return _to_summary(
        skill,
        owner_name=user.name,
        attached_agents_count=counts.get(skill.id, 0),
        file_count=file_counts.get(skill.id, 1),
        usage=total_usage_map.get(skill.id),
        has_tracked_agents=has_tracked_map.get(skill.id, False),
        agent_usage=agent_usage_map.get(skill.id) or SkillUsageSummary(),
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
        await _notify_agent_skills_changed(session, [agent_id]) if removed else {}
    )
    await session.commit()
    _nudge_after_commit(revisions)
    return Response(status_code=204)

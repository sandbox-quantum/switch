"""Gateway REST routes for Library skills, import/re-import, limits, and agent attachments."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
from datetime import UTC, datetime
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from switch_core.db.models import (
    Agent,
    AgentController,
    AgentDefinition,
    Skill,
    User,
    require_tenant_id,
)
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillBundle, SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_session,
    get_user_store,
)
from switch_core.skill_import import (
    ImportedSkillBundle,
    SkillImportError,
    acquire_import_slot,
    import_from_folder,
    import_from_zip_stream,
    release_import_slot,
)
from switch_core.skill_limits import get_skill_limits
from switch_core.skill_validation import (
    compute_skill_bundle_sha256,
    extract_frontmatter_description,
    extract_frontmatter_name,
    get_skill_delivery_warning_cached,
    is_executable_skill_file,
    render_skill_markdown,
    validate_skill_content,
    validate_skill_description,
    validate_skill_files,
    validate_skill_name,
    validate_skill_title,
    validate_skill_total_bytes,
)

router = APIRouter()
_skill_store = SkillStore()
_definition_store = AgentDefinitionStore()


def get_skill_store() -> SkillStore:
    return _skill_store


class SkillsChangeNotifier(Protocol):
    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]: ...

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None: ...


_skills_change_notifier: SkillsChangeNotifier | None = None


def set_skills_change_notifier(notifier: SkillsChangeNotifier | None) -> None:
    """Register the management-layer notifier for skill attachment/edit changes."""
    global _skills_change_notifier
    _skills_change_notifier = notifier


async def _notify_agent_skills_changed(
    session: AsyncSession, agent_ids: list[str]
) -> dict[str, int]:
    """Bump managed agent definitions + controller revisions before commit."""
    if _skills_change_notifier is None or not agent_ids:
        return {}
    return await _skills_change_notifier.agent_skills_changed(
        session, require_tenant_id(), agent_ids
    )


def _nudge_after_commit(revisions: dict[str, int]) -> None:
    if _skills_change_notifier is not None and revisions:
        _skills_change_notifier.nudge_controllers(require_tenant_id(), revisions)


_ISOLATED_SKILLS_FEATURE = "skills.isolated"


class SkillLimitsResponse(BaseModel):
    upload_max_bytes: int
    max_skill_bytes: int
    max_file_bytes: int
    max_total_bytes: int
    max_extra_files: int
    max_skills_per_agent: int


class SkillAttachedAgent(BaseModel):
    id: str
    name: str
    display_name: str | None = None
    controller_supports_skills: bool | None = None


class SkillSummary(BaseModel):
    id: str
    slug: str
    title: str
    description: str
    owner_id: str
    owner_name: str | None = None
    attached_agents_count: int = 0
    file_count: int = 1
    source_kind: str | None = None
    imported_at: str | None = None
    delivery_warning: str | None = None
    created_at: str
    updated_at: str


class SkillDetail(SkillSummary):
    content: str
    files: dict[str, str] = Field(default_factory=dict)
    attached_agents: list[SkillAttachedAgent] = Field(default_factory=list)
    edited_since_import: bool = False


class SkillImportSkippedFile(BaseModel):
    path: str
    reason: str


class SkillImportPreviewFile(BaseModel):
    path: str
    size_bytes: int
    runnable: bool = False


class SkillReimportDiff(BaseModel):
    changed: int
    added: int
    removed: int


class SkillImportConfirmationResponse(BaseModel):
    requires_confirmation: bool = True
    preview_sha256: str
    slug: str
    suggested_slug: str
    existing_skill_id: str | None = None
    title: str
    description: str
    source_kind: str
    files: list[SkillImportPreviewFile]
    total_size_bytes: int
    skipped_files: list[SkillImportSkippedFile] = Field(default_factory=list)


class SkillReimportConfirmationResponse(BaseModel):
    requires_confirmation: bool = True
    preview_sha256: str
    skill_id: str
    slug: str
    title: str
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

    @field_validator("title")
    @classmethod
    def _title_ok(cls, v: str | None) -> str | None:
        return validate_skill_title(v)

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

    @field_validator("title")
    @classmethod
    def _title_ok(cls, v: str | None) -> str | None:
        return validate_skill_title(v)

    @field_validator("description")
    @classmethod
    def _description_ok(cls, v: str | None) -> str | None:
        return None if v is None else validate_skill_description(v)

    @field_validator("content")
    @classmethod
    def _content_ok(cls, v: str | None) -> str | None:
        # Lowered max_skill_bytes is enforced in update_skill only when content
        # actually changes so title/description edits on over-limit skills succeed.
        return None if v is None else validate_skill_content(v, max_bytes=sys.maxsize)

    @field_validator("files")
    @classmethod
    def _files_ok(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        # Allowlist and lowered per-file caps are checked in update_skill against
        # already-stored files so legacy/unchanged files can still be saved.
        return validate_skill_files(
            v, enforce_allowlist=False, max_file_bytes=sys.maxsize
        )


async def _delivery_warning_for(skill: Skill, content: str | None) -> str | None:
    if content is None:
        return None
    return await asyncio.to_thread(
        get_skill_delivery_warning_cached, skill.slug, skill.description, content
    )


def _to_summary(
    skill: Skill,
    *,
    owner_name: str | None,
    attached_agents_count: int,
    file_count: int,
    delivery_warning: str | None = None,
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
        source_kind=skill.source_kind,
        imported_at=str(skill.imported_at) if skill.imported_at is not None else None,
        delivery_warning=delivery_warning,
        created_at=str(skill.created_at),
        updated_at=str(skill.updated_at),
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
    imported_hash = bundle.skill.imported_content_sha256
    if not imported_hash:
        return False
    return compute_skill_bundle_sha256(bundle.content, bundle.files) != imported_hash


def _import_preview_sha256(imported: ImportedSkillBundle) -> str:
    return compute_skill_bundle_sha256(imported.content, imported.files)


def _reimport_preview_sha256(
    existing: SkillBundle, imported: ImportedSkillBundle
) -> str:
    """Hash tying a re-import confirmation to both the current stored skill state
    and the exact incoming bundle."""
    existing_sha = compute_skill_bundle_sha256(existing.content, existing.files)
    incoming_sha = compute_skill_bundle_sha256(imported.content, imported.files)
    payload = json.dumps(
        {
            "skill_id": existing.skill.id,
            "slug": existing.skill.slug,
            "title": existing.skill.title,
            "description": existing.skill.description,
            "existing_sha": existing_sha,
            "incoming_sha": incoming_sha,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _to_detail(
    bundle: SkillBundle,
    *,
    owner_name: str | None,
    attached_agents: list[Agent],
    skill_support: dict[str, bool] | None = None,
) -> SkillDetail:
    skill = bundle.skill
    support = skill_support or {}
    return SkillDetail(
        id=skill.id,
        slug=skill.slug,
        title=skill.title,
        description=skill.description,
        owner_id=skill.owner_id,
        owner_name=owner_name,
        attached_agents_count=len(attached_agents),
        file_count=bundle.file_count,
        source_kind=skill.source_kind,
        imported_at=str(skill.imported_at) if skill.imported_at is not None else None,
        delivery_warning=await _delivery_warning_for(skill, bundle.content),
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
            )
            for a in attached_agents
        ],
    )


async def _require_owned_skill(
    session: AsyncSession,
    store: SkillStore,
    skill_id: str,
    user: User,
    *,
    for_update: bool = False,
) -> Skill:
    skill = await store.get(session, skill_id, for_update=for_update)
    if skill is None or skill.owner_id != user.id:
        raise HTTPException(status_code=404, detail="Skill not found")
    return skill


async def _require_owned_bundle(
    session: AsyncSession,
    store: SkillStore,
    skill_id: str,
    user: User,
    *,
    for_update: bool = False,
) -> SkillBundle:
    bundle = await store.get_bundle(session, skill_id, for_update=for_update)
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
            SkillImportPreviewFile(
                path=path,
                size_bytes=len(text.encode("utf-8")),
                runnable=is_executable_skill_file(path),
            )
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


def _format_upload_mb(limit_bytes: int) -> str:
    mb = limit_bytes / (1024 * 1024)
    return f"{int(mb)} MB" if mb.is_integer() else f"{mb:.1f} MB"


async def _read_upload_to_spool(
    upload: UploadFile, limit: int, err_msg: str
) -> tempfile.SpooledTemporaryFile[bytes]:
    if upload.size is not None and upload.size > limit:
        raise SkillImportError(err_msg, status_code=400, error_code="archive_too_large")
    spool: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
        max_size=1024 * 1024
    )
    total = 0
    try:
        while True:
            chunk = await upload.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise SkillImportError(
                    err_msg, status_code=400, error_code="archive_too_large"
                )
            spool.write(chunk)
        spool.seek(0)
        return spool
    except BaseException:
        spool.close()
        raise


async def _parse_import_request(
    request: Request,
    *,
    caller_id: str | None = None,
) -> tuple[ImportedSkillBundle, dict[str, Any]]:
    """Parse multipart (zip or folder) import payload, acquiring an import slot
    before reading upload bytes into memory."""
    content_type = (request.headers.get("content-type") or "").lower()
    if not content_type.startswith("multipart/form-data"):
        raise HTTPException(
            status_code=415,
            detail="Expected multipart/form-data (.zip file or folder upload)",
        )

    try:
        acquire_import_slot(caller_id=caller_id)
    except SkillImportError as exc:
        _raise_import_error(exc)

    handed_off = False
    form: Any = None
    try:
        try:
            form = await request.form()
        except Exception as exc:
            # Catch python_multipart.exceptions.MultipartParseError and malformed
            # boundary / header ValueErrors as 400 rather than 500.
            exc_name = type(exc).__name__
            if isinstance(exc, ValueError) or "Multipart" in exc_name:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid multipart upload.",
                ) from exc
            raise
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

        raw_preview_sha = form.get("preview_sha256")
        opts: dict[str, Any] = {
            "confirm_skipped": _parse_bool_flag(form.get("confirm_skipped")),
            "confirm": _parse_bool_flag(form.get("confirm")),
            "preview": _parse_bool_flag(form.get("preview")),
            "preview_sha256": (
                raw_preview_sha.strip()
                if isinstance(raw_preview_sha, str) and raw_preview_sha.strip()
                else None
            ),
            "title": str(form.get("title") or "").strip() or None,
            "slug": str(form.get("slug") or "").strip() or None,
            "locally_skipped": locally_skipped,
        }
        upload_limit = get_skill_limits().upload_max_bytes
        limit_label = _format_upload_mb(upload_limit)

        zip_item = form.get("file")
        if isinstance(zip_item, UploadFile):
            spool: tempfile.SpooledTemporaryFile[bytes] | None = None
            spool_handed_off = False
            try:
                spool = await _read_upload_to_spool(
                    zip_item,
                    upload_limit,
                    f"That zip is too big to upload (more than {limit_label}).",
                )
                fname = (zip_item.filename or "imported-skill").rsplit(".", 1)[0]
                handed_off = True
                spool_handed_off = True
                bundle = await import_from_zip_stream(
                    spool,
                    fallback_name=fname,
                    slot_held=True,
                    caller_id=caller_id,
                    close_stream=True,
                )
            except SkillImportError as exc:
                _raise_import_error(exc)
            finally:
                if spool is not None and not spool_handed_off:
                    spool.close()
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
                    remaining = upload_limit - total_bytes
                    data = await _read_upload_bounded(
                        upload,
                        remaining,
                        f"That folder is too big to upload (more than {limit_label}).",
                    )
                    total_bytes += len(data)
                    entries.append((rel, data))
                folder_name = (
                    str(form.get("folder_name") or "").strip() or "imported-skill"
                )
                handed_off = True
                bundle = await import_from_folder(
                    entries,
                    fallback_name=folder_name,
                    slot_held=True,
                    caller_id=caller_id,
                )
            except SkillImportError as exc:
                _raise_import_error(exc)
            return bundle, opts

        raise HTTPException(
            status_code=400,
            detail="Upload a .zip file or a folder.",
        )
    finally:
        try:
            if not handed_off:
                release_import_slot(caller_id=caller_id)
        finally:
            if form is not None:
                await form.close()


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


def _is_duplicate_slug_error(exc: IntegrityError) -> bool:
    orig = exc.orig
    constraint = getattr(orig, "constraint_name", None)
    if constraint is None:
        diag = getattr(orig, "diag", None)
        constraint = getattr(diag, "constraint_name", None)
    if constraint == "uq_user_skills_tenant_owner_slug":
        return True
    return "uq_user_skills_tenant_owner_slug" in str(orig or exc)


def _is_concurrent_write_error(exc: DBAPIError) -> bool:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return code in {"23505", "40P01", "40001"}


@router.get("/skills/limits", response_model=SkillLimitsResponse)
async def get_skills_limits(
    _user: Annotated[User, Depends(get_current_user)],
) -> SkillLimitsResponse:
    """Return the active server-configured skill size and count limits."""
    return SkillLimitsResponse(**get_skill_limits().as_dict())


@router.post("/skills/import")
async def import_skill(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> JSONResponse:
    bundle, opts = await _parse_import_request(request, caller_id=user.id)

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
    try:
        validated_title = validate_skill_title(opts.get("title"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    final_title = validated_title or bundle.title or suggested_slug
    preview_only = _parse_bool_flag(opts.get("preview"))
    confirm_skipped = _parse_bool_flag(opts.get("confirm_skipped"))
    confirm = _parse_bool_flag(opts.get("confirm"))

    final_slug = base_slug if explicit_slug else suggested_slug
    # Run full validation BEFORE returning preview so preview never passes what save refuses.
    try:
        canonical_content = await asyncio.to_thread(
            render_skill_markdown,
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

    computed_preview_sha = _import_preview_sha256(bundle)

    if preview_only or (all_skipped and not confirm_skipped):
        preview_list, total_bytes = _preview_files(canonical_content, bundle.files)
        resp = SkillImportConfirmationResponse(
            requires_confirmation=True,
            preview_sha256=computed_preview_sha,
            slug=base_slug,
            suggested_slug=suggested_slug,
            existing_skill_id=existing_skill_id,
            title=final_title,
            description=bundle.description,
            source_kind=bundle.source_kind,
            files=preview_list,
            total_size_bytes=total_bytes,
            skipped_files=all_skipped,
        )
        return JSONResponse(status_code=200, content=resp.model_dump())

    submitted_preview_sha = opts.get("preview_sha256")
    if confirm or confirm_skipped or submitted_preview_sha is not None:
        if submitted_preview_sha != computed_preview_sha:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "preview_changed",
                    "message": (
                        "The skill files changed since the preview. "
                        "Review the preview again before importing."
                    ),
                },
            )

    if explicit_slug and existing_skill_id is not None:
        raise HTTPException(
            status_code=409,
            detail=f"You already have a skill named '{final_slug}'",
        )

    tenant_id = require_tenant_id()
    owner_id = user.id
    owner_name = user.name
    imported_sha = compute_skill_bundle_sha256(canonical_content, bundle.files)
    skill = Skill(
        tenant_id=tenant_id,
        slug=final_slug,
        title=final_title,
        description=bundle.description,
        owner_id=owner_id,
        source_kind=bundle.source_kind,
        imported_content_sha256=imported_sha,
        imported_at=datetime.now(UTC),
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
        raise HTTPException(
            status_code=409,
            detail="This skill is being updated by another request. Try again.",
        ) from exc
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    detail = await _to_detail(created, owner_name=owner_name, attached_agents=[])
    return JSONResponse(status_code=201, content=detail.model_dump())


@router.post("/skills/{skill_id}/reimport")
async def reimport_skill(
    skill_id: str,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> JSONResponse:
    # End the ownership-check read transaction before reading/unpacking the upload body.
    existing_bundle = await _require_owned_bundle(session, store, skill_id, user)
    await session.commit()

    imported, opts = await _parse_import_request(request, caller_id=user.id)
    confirm = _parse_bool_flag(opts.get("confirm"))

    if not confirm:
        existing_skill = existing_bundle.skill
        imported_fm_name = extract_frontmatter_name(imported.content)
        renamed_from = (
            imported_fm_name
            if imported_fm_name and imported_fm_name != existing_skill.slug
            else None
        )
        description_preserved = bool(
            not imported.description and existing_skill.description
        )
        effective_description = (
            imported.description if imported.description else existing_skill.description
        )
        try:
            canonical_content = await asyncio.to_thread(
                render_skill_markdown,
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

        preview_list, total_bytes = _preview_files(canonical_content, imported.files)
        resp = SkillReimportConfirmationResponse(
            requires_confirmation=True,
            preview_sha256=_reimport_preview_sha256(existing_bundle, imported),
            skill_id=existing_skill.id,
            slug=existing_skill.slug,
            title=existing_skill.title,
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

    submitted_preview_sha = opts.get("preview_sha256")
    if not submitted_preview_sha:
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "preview_changed",
                "message": (
                    "Preview confirmation token is required. "
                    "Review the preview again before replacing this skill."
                ),
            },
        )

    # Re-read under FOR UPDATE so any edit between preview and confirm is detected atomically.
    try:
        locked_bundle = await _require_owned_bundle(
            session, store, skill_id, user, for_update=True
        )
        locked_sha = _reimport_preview_sha256(locked_bundle, imported)
        if submitted_preview_sha != locked_sha:
            await session.rollback()
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "preview_changed",
                    "message": (
                        "This skill changed since you opened the preview. "
                        "Review the preview again before replacing it."
                    ),
                },
            )

        existing_skill = locked_bundle.skill
        imported_fm_name = extract_frontmatter_name(imported.content)
        renamed_from = (
            imported_fm_name
            if imported_fm_name and imported_fm_name != existing_skill.slug
            else None
        )
        effective_description = (
            imported.description if imported.description else existing_skill.description
        )
        try:
            canonical_content = await asyncio.to_thread(
                render_skill_markdown,
                existing_skill.slug,
                effective_description,
                imported.content,
                fallback_to_frontmatter=not bool(effective_description),
            )
            validate_skill_content(canonical_content)
            validate_skill_files(imported.files)
            validate_skill_total_bytes(canonical_content, imported.files)
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        diff = _compute_reimport_diff(
            locked_bundle.content,
            locked_bundle.files,
            canonical_content,
            imported.files,
        )
        skipped_payload = [
            SkillImportSkippedFile(path=s.path, reason=s.reason)
            for s in imported.skipped_files
        ]
        seen_skipped = {s.path for s in skipped_payload}
        for local_s in opts.get("locally_skipped") or []:
            if local_s.path not in seen_skipped:
                seen_skipped.add(local_s.path)
                skipped_payload.append(local_s)

        imported_sha = compute_skill_bundle_sha256(canonical_content, imported.files)
        updated = await store.update_fields(
            session,
            existing_skill.id,
            title=existing_skill.title,
            description=effective_description,
            content=canonical_content,
            files=imported.files,
            source_kind=imported.source_kind,
            imported_content_sha256=imported_sha,
            imported_at=datetime.now(UTC),
            update_source=True,
        )
        agents = await store.list_skill_agents(session, updated.skill.id)
        support = await _controller_skill_support(session, [a.id for a in agents])
        revisions = await _notify_agent_skills_changed(session, [a.id for a in agents])
        await session.commit()
    except HTTPException:
        raise
    except ValueError as exc:
        await session.rollback()
        if "Skill not found" in str(exc):
            raise HTTPException(status_code=404, detail="Skill not found") from exc
        raise
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="This skill is being updated by another request. Try again.",
        ) from exc
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    _nudge_after_commit(revisions)

    detail = await _to_detail(
        updated, owner_name=user.name, attached_agents=agents, skill_support=support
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
    contents = await store.main_contents(session, ids)
    warnings = await asyncio.gather(
        *(_delivery_warning_for(s, contents.get(s.id)) for s in skills)
    )
    return [
        _to_summary(
            s,
            owner_name=user.name,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
            delivery_warning=w,
        )
        for s, w in zip(skills, warnings, strict=True)
    ]


@router.post("/skills", response_model=SkillDetail, status_code=201)
async def create_skill(
    body: SkillCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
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
        canonical_content = await asyncio.to_thread(
            render_skill_markdown,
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
    skill = Skill(
        tenant_id=tenant_id,
        slug=body.slug,
        title=title,
        description=description,
        owner_id=user.id,
        source_kind="manual",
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
        raise HTTPException(
            status_code=409,
            detail="This skill is being updated by another request. Try again.",
        ) from exc
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    return await _to_detail(created, owner_name=user.name, attached_agents=[])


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
    return await _to_detail(
        bundle,
        owner_name=owner.name if owner else None,
        attached_agents=agents,
        skill_support=support,
    )


@router.patch("/skills/{skill_id}", response_model=SkillDetail)
async def update_skill(
    skill_id: str,
    body: SkillUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillDetail:
    try:
        bundle = await _require_owned_bundle(
            session, store, skill_id, user, for_update=True
        )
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
        content_body_changed = (
            body.content is not None and body.content != bundle.content
        )
        content_changed = (
            content_body_changed
            or (effective_slug is not None and effective_slug != skill.slug)
            or (effective_desc is not None and effective_desc != skill.description)
        )
        try:
            next_content = (
                await asyncio.to_thread(
                    render_skill_markdown,
                    next_slug,
                    next_desc,
                    raw_content,
                    fallback_to_frontmatter=body.description is None,
                )
                if content_changed
                else bundle.content
            )
            next_files = (
                dict(body.files) if body.files is not None else dict(bundle.files)
            )
            files_changed = body.files is not None and next_files != bundle.files
            if body.files is not None:
                validate_skill_files(
                    next_files,
                    enforce_allowlist=True,
                    allowed_existing_paths=set(bundle.files.keys()),
                    unchanged_existing_files=bundle.files,
                )
            if content_body_changed:
                validate_skill_content(next_content)
            if content_body_changed or files_changed:
                validate_skill_total_bytes(next_content, next_files)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        next_title = (
            (body.title.strip() or next_slug) if body.title is not None else None
        )
        effective_title = next_title if next_title is not None else skill.title

        anything_changed = (
            next_slug != skill.slug
            or effective_title != skill.title
            or next_desc != skill.description
            or next_content != bundle.content
            or next_files != bundle.files
        )
        if not anything_changed:
            agents = await store.list_skill_agents(session, skill.id)
            support = await _controller_skill_support(session, [a.id for a in agents])
            await session.commit()
            return await _to_detail(
                bundle,
                owner_name=user.name,
                attached_agents=agents,
                skill_support=support,
            )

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

        updated = await store.update_fields(
            session,
            skill.id,
            slug=next_slug if next_slug != skill.slug else None,
            title=next_title if effective_title != skill.title else None,
            description=next_desc if next_desc != skill.description else None,
            content=next_content if next_content != bundle.content else None,
            files=next_files if next_files != bundle.files else None,
        )
        agents = await store.list_skill_agents(session, updated.skill.id)
        revisions = await _notify_agent_skills_changed(session, [a.id for a in agents])
        await session.commit()
    except HTTPException:
        raise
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
                detail=f"You already have a skill named '{body.slug or ''}'",
            ) from exc
        raise HTTPException(
            status_code=409,
            detail="This skill is being updated by another request. Try again.",
        ) from exc
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    _nudge_after_commit(revisions)
    support = await _controller_skill_support(session, [a.id for a in agents])
    return await _to_detail(
        updated, owner_name=user.name, attached_agents=agents, skill_support=support
    )


@router.delete("/skills/{skill_id}", status_code=204)
async def delete_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> Response:
    try:
        skill = await _require_owned_skill(
            session, store, skill_id, user, for_update=True
        )
        affected_agent_ids = await store.delete(session, skill.id)
        revisions = await _notify_agent_skills_changed(session, affected_agent_ids)
        await session.commit()
    except HTTPException:
        raise
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="This skill is being updated by another request. Try again.",
        ) from exc
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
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
    await _require_owned_agent(session, agent_store, agent_id, user)
    skills = await store.list_agent_skills(session, agent_id)
    ids = [s.id for s in skills]
    counts = await store.attached_agent_counts(session, ids)
    file_counts = await store.file_counts(session, ids)
    contents = await store.main_contents(session, ids)
    warnings = await asyncio.gather(
        *(_delivery_warning_for(s, contents.get(s.id)) for s in skills)
    )
    return [
        _to_summary(
            s,
            owner_name=user.name if s.owner_id == user.id else None,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
            delivery_warning=w,
        )
        for s, w in zip(skills, warnings, strict=True)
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
    tenant_id = require_tenant_id()
    try:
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
            raise HTTPException(status_code=404, detail="Agent not found")
        if locked_agent.owner_id != user.id:
            raise HTTPException(
                status_code=403, detail="Only the agent's owner can manage its skills"
            )
        skill = await _require_owned_skill(
            session, store, skill_id, user, for_update=True
        )
        existing = await store.list_agent_skills(session, agent_id)
        already = any(s.id == skill.id for s in existing)
        if not already:
            def_row = await _definition_store.get_for_agent(
                session, tenant_id, agent_id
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
            max_skills = get_skill_limits().max_skills_per_agent
            combined_names = system_names | {s.slug for s in existing} | {skill.slug}
            if len(combined_names) > max_skills:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"An agent can have at most {max_skills} skills total "
                        "(including built-in template skills)"
                    ),
                )
        added = await store.attach_to_agent(session, agent_id, skill.id)
        revisions = (
            await _notify_agent_skills_changed(session, [agent_id]) if added else {}
        )
        await session.commit()
    except HTTPException:
        raise
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="This skill or agent changed while attaching. Try again.",
        ) from exc
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill or agent changed while attaching. Try again.",
            ) from exc
        raise
    _nudge_after_commit(revisions)
    counts = await store.attached_agent_counts(session, [skill.id])
    file_counts = await store.file_counts(session, [skill.id])
    return _to_summary(
        skill,
        owner_name=user.name,
        attached_agents_count=counts.get(skill.id, 0),
        file_count=file_counts.get(skill.id, 1),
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

"""Gateway REST routes for Library skills, import/re-import, limits, and agent attachments."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from switch_core.db.audit import AuditAction, record_audit_event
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
from switch_core.db.stores.skill_blob_store import (
    SkillBlobConflictError,
    SkillBlobStorageUnavailableError,
    skill_storage_deadline_override,
)
from switch_core.db.stores.skill_store import (
    KeptCopyNotAttachable,
    SkillBundle,
    SkillFilesMissingError,
    SkillStore,
    SkillUsage,
    built_in_skill_names,
    is_duplicate_slug_error,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user, require_tenant_admin
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_agent_store,
    get_client_lifecycle,
    get_session,
)
from switch_core.gateway.room_skills import SkillRoom, skill_rooms
from switch_core.room_skill_notices import (
    post_room_notice,
    skill_deleted_notice,
)
from switch_core.skill_access import can_edit_skill, can_read_skill, can_view_skill
from switch_core.skill_delivery import (
    SkillDeliveryStatus,
    SkillDeviceCode,
    definition_skills,
    device_skill_problems,
    resolve_own_skills,
    skill_list_statuses,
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
    frontmatter_for_others,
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
from switch_core.skills_service import (
    AttachAgentNotFound,
    AttachNotAgentOwner,
    KeptCopyNotEditableError,
    SkillAttachConflictError,
    SkillAttachLimitError,
    SkillNotOwnedError,
    SkillNotReadable,
    SkillSharingDisabledError,
    active_rooms_of,
    attach_skill_for_user,
    remove_skill_from_agent,
    share_skill_for_user,
    store_new_skill,
    store_skill_changes,
    unshare_skill_for_user,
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
from switch_core.telemetry.skills import (
    report_skill_deleted,
    report_skill_duplicated,
    report_skill_removed_by_admin,
    report_skill_sharing_setting_changed,
)

router = APIRouter()
logger = logging.getLogger(__name__)
_skill_store = SkillStore()
_definition_store = AgentDefinitionStore()
_user_store = UserStore()


def get_skill_store() -> SkillStore:
    return _skill_store


async def _raise_blob_conflict(session: AsyncSession, exc: Exception) -> NoReturn:
    await session.rollback()
    raise HTTPException(
        status_code=409,
        detail="This skill is being updated by another request. Try again.",
    ) from exc


async def _raise_files_missing(session: AsyncSession, exc: Exception) -> NoReturn:
    await session.rollback()
    raise HTTPException(
        status_code=409,
        detail={
            "code": "skill_files_missing",
            "message": (
                "Some of this skill's files are missing from storage. "
                "Ask your operator to run switch-skill-storage verify."
            ),
        },
    ) from exc


_ISOLATED_SKILLS_FEATURE = "skills.isolated"


class SkillLimitsResponse(BaseModel):
    upload_max_bytes: int
    max_skill_bytes: int
    max_file_bytes: int
    max_total_bytes: int
    max_extra_files: int
    max_skills_per_agent: int
    max_skills_per_room: int
    max_room_skills_per_agent: int
    max_skill_rooms_per_agent: int


class SkillAttachedAgent(BaseModel):
    id: str
    name: str
    display_name: str | None = None
    controller_supports_skills: bool | None = None


class SkillKept(BaseModel):
    """Why the caller holds this copy, and whose skill it was.

    ``owner_name`` is the original owner, looked up live: it is null, and
    ``owner_in_workspace`` false, once that account is gone. The version the
    copy pins is the skill's own ``updated_at``.
    """

    owner_id: str | None = None
    owner_name: str | None = None
    owner_in_workspace: bool = False
    kept_at: str | None = None
    reason: str | None = None


class SkillSummary(BaseModel):
    id: str
    slug: str
    title: str
    description: str
    owner_id: str
    owner_name: str | None = None
    owner_in_workspace: bool = True
    # "private", or "public" once the owner shared it with the workspace.
    read_visibility: str = "private"
    can_edit: bool = True
    has_scripts: bool = False
    # The caller's own agents that have it. Other people's are only counted,
    # and only for the owner: everyone else gets null for both.
    attached_agents_count: int = 0
    others_agents_count: int | None = None
    others_people_count: int | None = None
    # Rooms it is on, whoever can see them: the owner's to know, as a number,
    # before they stop sharing or delete it. Null for everyone else.
    rooms_count: int | None = None
    kept: SkillKept | None = None
    # Shown only because the viewer is a workspace admin and sharing is off:
    # view-only, to remove it. It can't be attached, duplicated or delivered.
    hidden_by_sharing_off: bool = False
    file_count: int = 1
    source_kind: str | None = None
    imported_at: str | None = None
    delivery_warning: str | None = None
    # On an agent's skills list, for an agent a controller runs: whether the
    # skill reached the agent's device (`skill_delivery.SkillDeliveryStatus`)
    # and why not (`SkillDeviceCode`). Null elsewhere. What the device says of
    # the agent's skills as a whole is the managed agent's `skills_note`.
    status: SkillDeliveryStatus | None = None
    device_code: SkillDeviceCode | None = None
    created_at: str
    updated_at: str


class SkillDetail(SkillSummary):
    content: str
    files: dict[str, str] = Field(default_factory=dict)
    attached_agents: list[SkillAttachedAgent] = Field(default_factory=list)
    # The rooms it is on that the viewer can see.
    rooms: list[SkillRoom] = Field(default_factory=list)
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


@dataclass(frozen=True, slots=True)
class _Shown:
    """What a response says about a skill beyond its own row, for one viewer."""

    owner_name: str | None
    owner_in_workspace: bool
    usage: SkillUsage
    kept: SkillKept | None


async def _describe_skills(
    session: AsyncSession, store: SkillStore, skills: Sequence[Skill], viewer: User
) -> dict[str, _Shown]:
    """Owner, reach and kept-copy details for ``skills`` as ``viewer`` sees them."""
    if not skills:
        return {}
    usage = await store.usage_counts(session, [s.id for s in skills], viewer.id)
    people = {s.owner_id for s in skills} | {
        s.kept_from_owner_id for s in skills if s.kept_from_owner_id is not None
    }
    names = await _user_store.names_by_id(session, people)
    staying = await _user_store.on_roster(session, require_tenant_id(), people)
    return {
        s.id: _Shown(
            owner_name=names.get(s.owner_id),
            owner_in_workspace=s.owner_id in staying,
            usage=usage.get(s.id) or SkillUsage(),
            kept=(
                SkillKept(
                    owner_id=s.kept_from_owner_id,
                    owner_name=(
                        names.get(s.kept_from_owner_id)
                        if s.kept_from_owner_id is not None
                        else None
                    ),
                    owner_in_workspace=s.kept_from_owner_id in staying,
                    kept_at=str(s.kept_at) if s.kept_at is not None else None,
                    reason=s.kept_reason,
                )
                if s.is_kept_copy
                else None
            ),
        )
        for s in skills
    }


def _summary_fields(
    skill: Skill,
    shown: _Shown,
    viewer: User,
    *,
    file_count: int,
    has_scripts: bool,
    delivery_warning: str | None,
    hidden: bool = False,
) -> dict[str, Any]:
    # How widely a skill is used is the owner's to know, and only as numbers.
    is_owner = skill.owner_id == viewer.id
    return {
        "id": skill.id,
        "slug": skill.slug,
        "title": skill.title,
        "description": skill.description,
        "owner_id": skill.owner_id,
        "owner_name": shown.owner_name,
        "owner_in_workspace": shown.owner_in_workspace,
        "read_visibility": skill.read_visibility,
        "can_edit": can_edit_skill(skill, viewer.id) and not hidden,
        "hidden_by_sharing_off": hidden,
        "has_scripts": has_scripts,
        # Hidden by sharing off, it is on nobody's agent right now: say so,
        # rather than count attachments the switch keeps from being used.
        "attached_agents_count": 0 if hidden else shown.usage.own_agents,
        "others_agents_count": shown.usage.others_agents if is_owner else None,
        "others_people_count": shown.usage.others_people if is_owner else None,
        "rooms_count": shown.usage.rooms if is_owner else None,
        "kept": shown.kept,
        "file_count": file_count,
        "source_kind": skill.source_kind,
        "imported_at": (
            str(skill.imported_at) if skill.imported_at is not None else None
        ),
        "delivery_warning": delivery_warning,
        "created_at": str(skill.created_at),
        "updated_at": str(skill.updated_at),
    }


async def _summaries_for(
    session: AsyncSession,
    store: SkillStore,
    skills: Sequence[Skill],
    viewer: User,
    *,
    hidden: bool = False,
) -> list[SkillSummary]:
    """``skills`` as ``viewer`` is shown them in a list. ``hidden`` marks a
    list an admin sees only because sharing is off."""
    if not skills:
        return []
    ids = [s.id for s in skills]
    shown = await _describe_skills(session, store, skills, viewer)
    file_counts = await store.file_counts(session, ids)
    with_scripts = await store.skills_with_scripts(session, ids)
    try:
        with skill_storage_deadline_override(2.0):
            contents = await store.main_contents(session, ids)
    except SkillBlobStorageUnavailableError as exc:
        logger.warning(
            "Skill storage unavailable while listing skills; omitting delivery warnings: %s",
            exc,
        )
        contents = {}
    warnings = await asyncio.gather(
        *(_delivery_warning_for(s, contents.get(s.id)) for s in skills)
    )
    return [
        SkillSummary(
            **_summary_fields(
                s,
                shown[s.id],
                viewer,
                file_count=file_counts.get(s.id, 1),
                has_scripts=s.id in with_scripts,
                delivery_warning=w,
                hidden=hidden,
            )
        )
        for s, w in zip(skills, warnings, strict=True)
    ]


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


def _attached_agents(
    agents: Sequence[Agent], support: dict[str, bool]
) -> list[SkillAttachedAgent]:
    return [
        SkillAttachedAgent(
            id=a.id,
            name=a.name,
            display_name=a.display_name,
            controller_supports_skills=support.get(a.id),
        )
        for a in agents
    ]


async def _own_attached_agents(
    session: AsyncSession, store: SkillStore, skill_id: str, viewer: User
) -> list[SkillAttachedAgent]:
    """``viewer``'s own agents that have the skill. A response names no others:
    once a skill is shared, the rest belong to other people."""
    agents = await store.list_skill_agents_of_owner(session, skill_id, viewer.id)
    support = await _controller_skill_support(session, [a.id for a in agents])
    return _attached_agents(agents, support)


async def _detail_for(
    session: AsyncSession,
    store: SkillStore,
    bundle: SkillBundle,
    viewer: User,
    *,
    hidden: bool = False,
) -> SkillDetail:
    """``bundle`` as ``viewer`` is shown it on the skill's page. ``hidden``:
    an admin sees it only because sharing is off."""
    skill = bundle.skill
    shown = (await _describe_skills(session, store, [skill], viewer))[skill.id]
    return SkillDetail(
        **_summary_fields(
            skill,
            shown,
            viewer,
            file_count=bundle.file_count,
            has_scripts=any(is_executable_skill_file(path) for path in bundle.files),
            delivery_warning=await _delivery_warning_for(skill, bundle.content),
            hidden=hidden,
        ),
        content=bundle.content,
        files=dict(bundle.files),
        edited_since_import=_is_edited_since_import(bundle),
        attached_agents=(
            []
            if hidden
            else await _own_attached_agents(session, store, skill.id, viewer)
        ),
        rooms=(
            []
            if hidden
            else await skill_rooms(
                session, skill, viewer, await _user_store.administers(session, viewer)
            )
        ),
    )


def _skill_not_found() -> HTTPException:
    """One answer for a skill that does not exist and for one the caller may
    not read, so nobody can tell which ids are other people's private skills."""
    return HTTPException(status_code=404, detail="Skill not found")


async def _require_readable_bundle(
    session: AsyncSession,
    store: SkillStore,
    skill_id: str,
    user: User,
    *,
    sharing_on: bool,
    for_update: bool = False,
) -> SkillBundle:
    """A skill the caller may use (`can_read_skill`), with its files."""
    # The files are loaded only for someone who may read them, so a skill the
    # caller can't see answers as fast as one that doesn't exist.
    skill = await store.get(session, skill_id, for_update=for_update)
    if skill is None or not can_read_skill(skill, user.id, sharing_on=sharing_on):
        raise _skill_not_found()
    try:
        return await store.load_bundle(session, skill)
    except SkillFilesMissingError as exc:
        await _raise_files_missing(session, exc)


_ADMIN_REQUIRED = "Workspace admin access required"


async def _require_viewable_bundle(
    session: AsyncSession, store: SkillStore, skill_id: str, user: User
) -> tuple[SkillBundle, bool]:
    """A skill the caller may look at (`can_view_skill`), with its files, and
    whether they see it only as an admin while sharing is off.

    Whether the caller administers the workspace is read only for a skill
    they couldn't otherwise see while sharing is off, so the usual path pays
    nothing for it.
    """
    sharing_on = await store.sharing_on(session)
    skill = await store.get(session, skill_id)
    if skill is None:
        raise _skill_not_found()
    if can_read_skill(skill, user.id, sharing_on=sharing_on):
        try:
            return await store.load_bundle(session, skill), False
        except SkillFilesMissingError as exc:
            await _raise_files_missing(session, exc)
    if sharing_on or not can_view_skill(
        skill,
        user.id,
        sharing_on=False,
        is_admin=await _user_store.administers(session, user),
    ):
        raise _skill_not_found()
    try:
        return await store.load_bundle(session, skill), True
    except SkillFilesMissingError as exc:
        await _raise_files_missing(session, exc)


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
        raise _skill_not_found()
    return skill


async def _require_owned_bundle(
    session: AsyncSession,
    store: SkillStore,
    skill_id: str,
    user: User,
    *,
    for_update: bool = False,
) -> SkillBundle:
    skill = await _require_owned_skill(
        session, store, skill_id, user, for_update=for_update
    )
    try:
        return await store.load_bundle(session, skill)
    except SkillFilesMissingError as exc:
        await _raise_files_missing(session, exc)


async def _require_owned_agent(
    session: AsyncSession, agent_id: str, user: User
) -> Agent:
    # Looked up in the request's workspace, not left to row-level security:
    # an agent in another workspace is not found here, whoever owns it.
    agent = (
        await session.execute(
            select(Agent).where(
                Agent.id == agent_id, Agent.tenant_id == require_tenant_id()
            )
        )
    ).scalar_one_or_none()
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
) -> tuple[str, Skill | None]:
    """Return ``(suggested_slug, the_owner's_skill_that_has_base_slug)``.

    A copy the owner kept of someone else's skill holds its short name like
    any other skill of theirs.
    """
    existing = await store.get_by_owner_slug(session, owner_id, base_slug)
    if existing is None:
        return base_slug, None
    for n in range(2, 100):
        candidate = f"{base_slug[:58]}-{n}"
        if await store.get_by_owner_slug(session, owner_id, candidate) is None:
            return candidate, existing
    return f"{base_slug[:54]}-copy", existing


async def _slug_taken_detail(
    session: AsyncSession, store: SkillStore, existing: Skill, slug: str
) -> str:
    """Why ``slug`` is not free for the caller, who owns ``existing``."""
    if not existing.is_kept_copy:
        return f"You already have a skill named '{slug}'"
    # A kept copy is in no list, so say what is holding the name; whose it
    # was is someone else's to tell only while sharing is on.
    if not await store.sharing_on(session):
        return "A copy you kept of someone else's skill uses this short name."
    owner_id = existing.kept_from_owner_id
    name = (
        (await _user_store.names_by_id(session, {owner_id})).get(owner_id)
        if owner_id is not None
        else None
    )
    whose = f"{name}'s" if name else "a former member's"
    return f"A copy you kept of {whose} skill uses this short name."


_KEPT_COPY_READ_ONLY = (
    "A kept copy can't be changed. Duplicate it to your Library and change "
    "the duplicate."
)


async def _kept_copy_refused(session: AsyncSession, store: SkillStore) -> HTTPException:
    """The answer to changing a kept copy: hidden (404) while sharing is off,
    as every read of it is, and read-only (409) while it is on."""
    if not await store.sharing_on(session):
        return _skill_not_found()
    return HTTPException(status_code=409, detail=_KEPT_COPY_READ_ONLY)


def _name_locked_detail(slug: str) -> str:
    """A shared skill's short name is its name on other people's agents."""
    return (
        f"The name in SKILL.md must stay '{slug}' while the skill is shared. "
        "Make it private to change it."
    )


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


class SkillSharingSetting(BaseModel):
    """The workspace's "Members can share skills" setting."""

    model_config = ConfigDict(extra="forbid")

    members_can_share_skills: bool


class SkillSharingSettingState(BaseModel):
    members_can_share_skills: bool
    # For a workspace admin: how many agents have a skill that sharing off
    # hides (someone else's, or a kept copy), for the question asked before
    # turning it off. Null for everyone else.
    agents_affected: int | None = None


@router.get("/skills/sharing-setting", response_model=SkillSharingSettingState)
async def get_skill_sharing_setting(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    impact: Annotated[bool, Query()] = False,
) -> SkillSharingSettingState:
    """Whether members of this workspace can share skills. Any member may ask:
    both clients grey out Share when it is off. With ``impact``, a workspace
    admin is also told how many agents turning it off would affect."""
    on = await store.sharing_on(session)
    affected = (
        len(await store.agents_with_hidden_skills(session))
        if impact and await _user_store.administers(session, user)
        else None
    )
    return SkillSharingSettingState(
        members_can_share_skills=on, agents_affected=affected
    )


@router.put("/skills/sharing-setting", response_model=SkillSharingSetting)
async def put_skill_sharing_setting(
    body: SkillSharingSetting,
    user: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillSharingSetting:
    """Turn skill sharing on or off for this workspace. Workspace admins only.

    Off hides every skill that came from someone else, kept copies included,
    wherever skills are read, listed, attached or delivered. Nothing is
    deleted, so turning it back on restores them. Either way, the agents with
    a skill the switch hides or shows again are told to fetch their skills
    again; machines that are off catch up when they reconnect.
    """
    tenant_id = require_tenant_id()
    on = body.members_can_share_skills
    revisions: dict[str, int] = {}
    try:
        # Takes the workspace row before choosing agents, so every attach that
        # got in ahead of the switch is among them (`sharing_on(lock=True)`).
        changed = await store.set_sharing_on(session, on)
        if changed:
            agent_ids = await store.agents_with_hidden_skills(session)
            revisions = await _notify_agent_skills_changed(session, agent_ids)
            await record_audit_event(
                session,
                tenant_id=tenant_id,
                actor_user_id=user.id,
                action=(
                    AuditAction.SKILL_SHARING_ENABLED
                    if on
                    else AuditAction.SKILL_SHARING_DISABLED
                ),
                target_type="tenant",
                target_id=tenant_id,
                details={"agents_resynced": len(agent_ids)},
            )
            report_skill_sharing_setting_changed(
                session,
                current_telemetry(),
                enabled=on,
                agent_count=len(agent_ids),
            )
        await session.commit()
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="Skills are being changed by another request. Try again.",
            ) from exc
        raise
    _nudge_after_commit(revisions)
    return SkillSharingSetting(members_can_share_skills=on)


class SkillRemovalPreview(BaseModel):
    """What "Remove from workspace" would take away: counts only."""

    title: str
    agents_count: int
    people_count: int
    # Rooms it is on, which it comes off too.
    rooms_count: int = 0


class SkillRemovalResult(BaseModel):
    agents_count: int
    people_count: int
    # False when the skill itself was no longer there to remove: its owner
    # made it private or deleted it a moment before, and only the copies
    # other people kept went.
    source_deleted: bool
    # Of those, whether the owner still has it as a private skill (made
    # private), rather than having deleted it.
    owner_kept: bool = False
    # Whose skill it was, for saying who still has it: null once that
    # account is gone.
    owner_name: str | None = None


class SkillRemovalNoticeResponse(BaseModel):
    id: str
    skill_id: str
    skill_title: str
    skill_slug: str
    was_owner: bool
    # The caller's agents it came off: `[{"id", "name"}]`.
    agents: list[dict[str, str]]
    removed_at: str


@router.get("/skills/removal-notices", response_model=list[SkillRemovalNoticeResponse])
async def list_skill_removal_notices(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> list[SkillRemovalNoticeResponse]:
    """The skills a workspace admin removed that the caller owned or had on an
    agent, from the last 30 days, newest first."""
    return [
        SkillRemovalNoticeResponse(
            id=notice.id,
            skill_id=notice.skill_id,
            skill_title=notice.skill_title,
            skill_slug=notice.skill_slug,
            was_owner=notice.was_owner,
            agents=list(notice.agents),
            removed_at=str(notice.removed_at),
        )
        for notice in await store.removal_notices(session, user.id)
    ]


@router.delete("/skills/removal-notices/{notice_id}", status_code=204)
async def dismiss_skill_removal_notice(
    notice_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> Response:
    """Dismiss one of the caller's removal notices."""
    if not await store.dismiss_removal_notice(session, user.id, notice_id):
        raise HTTPException(status_code=404, detail="Notice not found")
    await session.commit()
    return Response(status_code=204)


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

    suggested_slug, taken_by = await _find_available_slug(
        session, store, user.id, base_slug
    )
    # A kept copy can't be replaced, so it is never offered as the existing skill.
    existing_skill_id = (
        taken_by.id if taken_by is not None and not taken_by.is_kept_copy else None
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

    if explicit_slug and taken_by is not None:
        raise HTTPException(
            status_code=409,
            detail=await _slug_taken_detail(session, store, taken_by, final_slug),
        )

    tenant_id = require_tenant_id()
    owner_id = user.id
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
        created = await store_new_skill(
            session,
            skill,
            content=canonical_content,
            files=bundle.files,
            telemetry=current_telemetry(),
            store=store,
        )
        await session.commit()
        await session.refresh(created.skill)
    except SkillBlobConflictError as exc:
        await _raise_blob_conflict(session, exc)
    except IntegrityError as exc:
        await session.rollback()
        if is_duplicate_slug_error(exc):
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
    detail = await _detail_for(session, store, created, user)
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
    is_kept_copy = existing_bundle.skill.is_kept_copy
    await session.commit()
    if is_kept_copy:
        raise await _kept_copy_refused(session, store)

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
        if renamed_from and existing_skill.read_visibility == "public":
            raise HTTPException(
                status_code=409, detail=_name_locked_detail(existing_skill.slug)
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
            attached_agents=await _own_attached_agents(
                session, store, existing_skill.id, user
            ),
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
        if renamed_from and existing_skill.read_visibility == "public":
            # Shared between the preview and now.
            await session.rollback()
            raise HTTPException(
                status_code=409, detail=_name_locked_detail(existing_skill.slug)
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
        updated = await store_skill_changes(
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
            change="reimport",
            updated_by_kind="user",
            telemetry=current_telemetry(),
            store=store,
        )
        # Everyone's agents that have it restart, whoever owns them, on the
        # rooms it is on as well as attached.
        revisions = await _notify_agent_skills_changed(
            session, await store.agents_receiving(session, [updated.skill.id])
        )
        await session.commit()
    except HTTPException:
        raise
    except SkillFilesMissingError as exc:
        await _raise_files_missing(session, exc)
    except ValueError as exc:
        await session.rollback()
        if "Skill not found" in str(exc):
            raise _skill_not_found() from exc
        raise
    except SkillBlobConflictError as exc:
        await _raise_blob_conflict(session, exc)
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

    detail = await _detail_for(session, store, updated, user)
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
    scope: Annotated[Literal["mine", "all", "hidden"], Query()] = "mine",
    include_kept: Annotated[bool, Query()] = False,
) -> list[SkillSummary]:
    """The caller's skills, and with ``scope=all`` the ones other people in the
    workspace share. ``include_kept`` adds the copies the caller keeps of
    skills other people stopped sharing, for the Library list; nothing that
    attaches asks for them.

    With sharing off, ``all`` is the caller's own. ``scope=hidden`` is for a
    workspace admin while sharing is off: the skills other people share that
    the switch hides, to look at and remove. Empty while sharing is on; 403
    for anyone but an admin.
    """
    if scope == "hidden":
        if not await _user_store.administers(session, user):
            raise HTTPException(status_code=403, detail=_ADMIN_REQUIRED)
        if await store.sharing_on(session):
            return []
        hidden = await store.list_hidden_shared(session, user.id)
        return await _summaries_for(session, store, hidden, user, hidden=True)
    sharing_on = await store.sharing_on(session)
    skills = await store.list_readable(
        session,
        user.id,
        include_shared=scope == "all" and sharing_on,
        # A kept copy is someone else's content: hidden while sharing is off.
        include_kept=include_kept and sharing_on,
    )
    return await _summaries_for(session, store, skills, user)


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
            detail=await _slug_taken_detail(session, store, existing, body.slug),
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
        created = await store_new_skill(
            session,
            skill,
            content=canonical_content,
            files=body.files,
            telemetry=current_telemetry(),
            store=store,
        )
        await session.commit()
        await session.refresh(created.skill)
    except SkillBlobConflictError as exc:
        await _raise_blob_conflict(session, exc)
    except IntegrityError as exc:
        await session.rollback()
        if is_duplicate_slug_error(exc):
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
    return await _detail_for(session, store, created, user)


@router.get("/skills/{skill_id}", response_model=SkillDetail)
async def get_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillDetail:
    try:
        bundle, hidden = await _require_viewable_bundle(session, store, skill_id, user)
        return await _detail_for(session, store, bundle, user, hidden=hidden)
    except SkillBlobStorageUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="Skill storage is temporarily unavailable. Try again.",
        ) from exc


@router.post("/skills/{skill_id}/share", response_model=SkillDetail)
async def share_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillDetail:
    """Let everyone in the workspace see the skill and attach it to their
    agents. Only its owner can, and only its owner goes on changing it.
    Refused while the workspace has sharing off."""
    try:
        try:
            outcome = await share_skill_for_user(
                session,
                user_id=user.id,
                skill_id=skill_id,
                telemetry=current_telemetry(),
                store=store,
            )
        except SkillSharingDisabledError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except SkillNotOwnedError as exc:
            raise _skill_not_found() from exc
        except SkillFilesMissingError as exc:
            await _raise_files_missing(session, exc)
        except KeptCopyNotEditableError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await session.commit()
    except HTTPException:
        raise
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    _nudge_after_commit(outcome.revisions)
    return await _detail_for(session, store, outcome.bundle, user)


@router.post("/skills/{skill_id}/unshare", response_model=SkillDetail)
async def unshare_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillDetail:
    """Make the skill private again. Only its owner can.

    Nothing stops it: other people whose agents use the skill keep a copy of
    it as it is now, which gets no further changes, and their agents carry on.
    """
    try:
        try:
            outcome = await unshare_skill_for_user(
                session,
                user_id=user.id,
                skill_id=skill_id,
                telemetry=current_telemetry(),
                store=store,
            )
        except SkillNotOwnedError as exc:
            raise _skill_not_found() from exc
        except SkillFilesMissingError as exc:
            await _raise_files_missing(session, exc)
        except KeptCopyNotEditableError as exc:
            # Someone else's content, never the holder's to share or not.
            raise await _kept_copy_refused(session, store) from exc
        await session.commit()
    except HTTPException:
        raise
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    _nudge_after_commit(outcome.revisions)
    return await _detail_for(session, store, outcome.bundle, user)


@router.post(
    "/skills/{skill_id}/duplicate", response_model=SkillDetail, status_code=201
)
async def duplicate_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillDetail:
    """Give the caller a private skill of their own with this one's files.

    For any skill they can read: one of theirs, one shared with the workspace,
    or a copy they kept. The duplicate takes the next short name the caller
    has free. Nothing ties it to the original afterwards, and no agent is
    moved onto it.
    """
    try:
        # Read under the row lock, so the files and the title are from one
        # save, and so an owner who stops sharing it has either finished
        # (not found) or waits.
        # Not for an admin looking at a skill sharing off hides: a duplicate
        # is a skill of their own, which they could then attach.
        source = await _require_readable_bundle(
            session,
            store,
            skill_id,
            user,
            sharing_on=await store.sharing_on(session),
            for_update=True,
        )
        slug, _taken_by = await _find_available_slug(
            session, store, user.id, source.skill.slug
        )
        content: str | None = None
        if source.skill.is_kept_copy or source.skill.owner_id != user.id:
            # Someone else's skill comes over as it reaches their agents: a
            # header the server writes, with only its name and description,
            # never the tool permissions or hooks it may carry. Its new owner
            # can add those back by editing, having read them. Always, even
            # where the size checks below would refuse it: the content they
            # check is the source's, less a few header lines.
            content = frontmatter_for_others(
                source.content, name=slug, description=source.skill.description
            )
        elif slug != source.skill.slug:
            # SKILL.md has to name the duplicate. One whose header can't be
            # rewritten, or that the longer name would push over a size limit,
            # is copied as it is, for its new owner to fix.
            try:
                content = await asyncio.to_thread(
                    render_skill_markdown,
                    slug,
                    source.skill.description,
                    source.content,
                    fallback_to_frontmatter=not bool(source.skill.description),
                )
                validate_skill_content(content)
                validate_skill_total_bytes(content, source.files)
            except ValueError:
                content = None
        created = await store.duplicate(
            session, source.skill, owner_id=user.id, slug=slug, content=content
        )
        report_skill_duplicated(
            session,
            current_telemetry(),
            source.skill,
            owner_id=user.id,
            file_count=created.file_count,
        )
        await session.commit()
        await session.refresh(created.skill)
    except HTTPException:
        raise
    except SkillFilesMissingError as exc:
        await _raise_files_missing(session, exc)
    except SkillBlobConflictError as exc:
        await _raise_blob_conflict(session, exc)
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    return await _detail_for(session, store, created, user)


@router.get("/skills/{skill_id}/removal-preview", response_model=SkillRemovalPreview)
async def preview_skill_removal(
    skill_id: str,
    _user: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillRemovalPreview:
    """How many agents of how many people "Remove from workspace" would take
    the skill off, kept copies included. Workspace admins only, whether
    sharing is on or off."""
    targets = await store.removal_targets(session, skill_id)
    if targets is None:
        raise _skill_not_found()
    named = targets.source or targets.kept_copies[0]
    rooms = dict(await store.room_counts(session, [skill_id]))
    return SkillRemovalPreview(
        title=named.title,
        agents_count=targets.agents_count,
        people_count=targets.people_count,
        rooms_count=rooms.get(skill_id, 0) if targets.source is not None else 0,
    )


@router.post(
    "/skills/{skill_id}/remove-from-workspace", response_model=SkillRemovalResult
)
async def remove_skill_from_workspace(
    skill_id: str,
    user: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillRemovalResult:
    """Delete a shared skill for its owner and everyone: every copy kept of
    it goes too, and it comes off every agent. Workspace admins only, whether
    sharing is on or off.

    The owner and everyone it came off are left a notice, and the workspace
    audit log records who removed what: the skill's name, owner, files and
    their hashes, never the content.
    """
    tenant_id = require_tenant_id()
    try:
        # The skill's row first (`removal_targets` takes it, and
        # `remove_from_workspace` takes it again), so an attach to a room
        # holding it lands before the rooms are read, never between.
        locked = await store.removal_targets(session, skill_id, lock=True)
        if locked is None:
            raise _skill_not_found()
        # The rooms it is on lose it only when the skill itself goes (a
        # private one keeps its rooms; only copies kept of it go): their
        # agents are read, and the rooms told, before the attachments go.
        source = locked.source if locked.source_deleted else None
        in_rooms = await store.agents_receiving(session, [skill_id]) if source else []
        told = await active_rooms_of(session, store, skill_id) if source else []
        deleted_notice = (
            skill_deleted_notice(
                skill=source,
                private=source.read_visibility != "public"
                or not await store.sharing_on(session),
            )
            if source
            else None
        )
        removed = await store.remove_from_workspace(session, skill_id)
        if removed is None:
            raise _skill_not_found()
        targets = removed.targets
        agent_ids = sorted(
            {agent_id for agent_id, _, _ in targets.agents} | set(in_rooms)
        )
        revisions = await _notify_agent_skills_changed(session, agent_ids)
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=user.id,
            action=AuditAction.SKILL_REMOVED_BY_ADMIN,
            target_type="skill",
            target_id=skill_id,
            details={
                "slug": removed.slug,
                "title": removed.title,
                "owner_user_id": removed.owner_id,
                "files": removed.files,
                "content_sha256": removed.content_sha256,
                "source_deleted": targets.source_deleted,
                "owner_kept": targets.owner_kept,
                "kept_copies_deleted": len(targets.kept_copies),
                "agents_detached": targets.agents_count,
                "people_affected": targets.people_count,
            },
        )
        report_skill_removed_by_admin(
            session,
            current_telemetry(),
            agent_count=targets.agents_count,
            people_count=targets.people_count,
            kept_copy_count=len(targets.kept_copies),
            source_deleted=targets.source_deleted,
        )
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill is being updated by another request. Try again.",
            ) from exc
        raise
    _nudge_after_commit(revisions)
    if deleted_notice is not None:
        for room in told:
            await post_room_notice(get_client_lifecycle(), room, deleted_notice)
    owner_name = (
        (await _user_store.names_by_id(session, {removed.owner_id})).get(
            removed.owner_id
        )
        if removed.owner_id is not None
        else None
    )
    return SkillRemovalResult(
        agents_count=targets.agents_count,
        people_count=targets.people_count,
        source_deleted=targets.source_deleted,
        owner_kept=targets.owner_kept,
        owner_name=owner_name,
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
        if skill.is_kept_copy:
            raise await _kept_copy_refused(session, store)

        effective_slug = body.slug
        if effective_slug is None and body.content is not None:
            fm_name = extract_frontmatter_name(body.content)
            if fm_name:
                try:
                    effective_slug = validate_skill_name(fm_name)
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
        next_slug = effective_slug if effective_slug is not None else skill.slug
        if next_slug != skill.slug and skill.read_visibility == "public":
            # Whether it came from the short-name field or from the `name:`
            # line of SKILL.md: other people's agents know the skill by it.
            raise HTTPException(
                status_code=409,
                detail=(
                    "The short name can't change while the skill is shared. "
                    "Make it private to change it."
                    if body.slug is not None
                    else _name_locked_detail(skill.slug)
                ),
            )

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
            detail = await _detail_for(session, store, bundle, user)
            await session.commit()
            return detail

        if next_slug != skill.slug:
            clash = await store.get_by_owner_slug(session, user.id, next_slug)
            if clash is not None and clash.id != skill.id:
                raise HTTPException(
                    status_code=409,
                    detail=await _slug_taken_detail(session, store, clash, next_slug),
                )
            attached_agents = await store.list_skill_agents(session, skill.id)
            for attached_agent in attached_agents:
                # Only the caller's own agents are ever named.
                whose = (
                    f"Agent '{attached_agent.name}'"
                    if attached_agent.owner_id == user.id
                    else "An agent that uses this skill"
                )
                # The caller's own skills were checked above. An agent can also
                # have a skill someone else shares, which delivery would drop
                # one of if both went by the same name.
                # Hidden by sharing off or not: it comes back when sharing does.
                others = await store.list_agent_skills(
                    session, attached_agent.id, sharing_on=True
                )
                if any(s.id != skill.id and s.slug == next_slug for s in others):
                    raise HTTPException(
                        status_code=409,
                        detail=f"{whose} already has a skill called '{next_slug}'",
                    )
                def_row = await _definition_store.get_for_agent(
                    session, require_tenant_id(), attached_agent.id
                )
                if def_row is not None and next_slug in built_in_skill_names(
                    def_row.definition
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"{whose} already has a built-in skill named '{next_slug}'"
                        ),
                    )

        updated = await store_skill_changes(
            session,
            skill.id,
            slug=next_slug if next_slug != skill.slug else None,
            title=next_title if effective_title != skill.title else None,
            description=next_desc if next_desc != skill.description else None,
            content=next_content if next_content != bundle.content else None,
            files=next_files if next_files != bundle.files else None,
            change="edit",
            updated_by_kind="user",
            telemetry=current_telemetry(),
            store=store,
        )
        # Everyone's agents that have it restart, whoever owns them, on the
        # rooms it is on as well as attached.
        revisions = await _notify_agent_skills_changed(
            session, await store.agents_receiving(session, [updated.skill.id])
        )
        await session.commit()
    except HTTPException:
        raise
    except SkillFilesMissingError as exc:
        await _raise_files_missing(session, exc)
    except ValueError as exc:
        await session.rollback()
        if "Skill not found" in str(exc):
            raise _skill_not_found() from exc
        raise
    except SkillBlobConflictError as exc:
        await _raise_blob_conflict(session, exc)
    except IntegrityError as exc:
        await session.rollback()
        if is_duplicate_slug_error(exc):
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
    return await _detail_for(session, store, updated, user)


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
        if skill.is_kept_copy and not await store.sharing_on(session):
            raise _skill_not_found()
        if skill.is_kept_copy and await store.list_skill_agents(session, skill.id):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A kept copy stays while an agent uses it. Detach it from "
                    "the agent to remove it."
                ),
            )
        was_shared = skill.read_visibility == "public"
        kept_copy = skill.is_kept_copy
        created_at = skill.created_at
        # The rooms it is on are told it went; named only where it was.
        told = await active_rooms_of(session, store, skill.id)
        deleted_notice = skill_deleted_notice(
            skill=skill, private=not was_shared or not await store.sharing_on(session)
        )
        # Read before the delete takes the attachments, room ones included.
        receiving = await store.agents_receiving(session, [skill.id])
        affected_agent_ids = await store.delete(session, skill.id)
        revisions = await _notify_agent_skills_changed(
            session, sorted(set(affected_agent_ids) | set(receiving))
        )
        report_skill_deleted(
            session,
            current_telemetry(),
            was_shared=was_shared,
            kept_copy=kept_copy,
            created_at=created_at,
            agent_count=len(affected_agent_ids),
        )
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
    for room in told:
        await post_room_notice(get_client_lifecycle(), room, deleted_notice)
    return Response(status_code=204)


@router.get("/agents/{agent_id}/skills", response_model=list[SkillSummary])
async def list_agent_skills(
    agent_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> list[SkillSummary]:
    await _require_owned_agent(session, agent_id, user)
    skills = await store.list_agent_skills(
        session, agent_id, sharing_on=await store.sharing_on(session)
    )
    summaries = await _summaries_for(session, store, skills, user)
    if not summaries:
        return summaries
    statuses = await _device_statuses(session, agent_id, skills)
    if statuses is None:
        return summaries
    return [
        summary.model_copy(
            update={
                "status": statuses[summary.slug][0],
                "device_code": statuses[summary.slug][1],
            }
        )
        for summary in summaries
    ]


async def _device_statuses(
    session: AsyncSession, agent_id: str, skills: Sequence[Skill]
) -> dict[str, tuple[SkillDeliveryStatus, SkillDeviceCode | None]] | None:
    """Whether each of the agent's listed skills reached its device, from the
    definition and its controller's last status report. None for an agent no
    controller runs, or one whose controller takes no Library skills
    (`delivery_warning` covers it). What the device says of the agent's skills
    as a whole is the agent's `skills_note`, where its status is served."""
    tenant_id = require_tenant_id()
    row = (
        await session.execute(
            select(AgentDefinition, AgentController)
            .outerjoin(
                AgentController,
                (AgentController.id == AgentDefinition.controller_id)
                & (AgentController.tenant_id == AgentDefinition.tenant_id),
            )
            .where(
                AgentDefinition.tenant_id == tenant_id,
                AgentDefinition.agent_id == agent_id,
            )
        )
    ).first()
    if row is None:
        return None
    definition, controller = row
    if controller is None or _ISOLATED_SKILLS_FEATURE not in (
        controller.features or []
    ):
        return None
    own = resolve_own_skills(
        definition_skills(definition.definition),
        [{"name": s.slug} for s in skills],
        log=False,
    )
    reported = (controller.status or {}).get("agents")
    entry = next(
        (
            each
            for each in (reported if isinstance(reported, list) else [])
            if isinstance(each, dict) and each.get("agent_id") == agent_id
        ),
        None,
    )
    problems = device_skill_problems(entry)
    return skill_list_statuses([s.slug for s in skills], own, problems)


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
    try:
        try:
            skill, added = await attach_skill_for_user(
                session,
                user_id=user.id,
                agent_id=agent_id,
                skill_id=skill_id,
                attached_by_kind="user",
                telemetry=current_telemetry(),
                store=store,
                definition_store=_definition_store,
            )
        except AttachAgentNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AttachNotAgentOwner as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except SkillNotReadable as exc:
            raise _skill_not_found() from exc
        except SkillAttachConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SkillAttachLimitError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        revisions = (
            await _notify_agent_skills_changed(session, [agent_id]) if added else {}
        )
        await session.commit()
    except HTTPException:
        raise
    except KeptCopyNotAttachable as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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
    [summary] = await _summaries_for(session, store, [skill], user)
    return summary


@router.delete("/agents/{agent_id}/skills/{skill_id}", status_code=204)
async def detach_skill_from_agent(
    agent_id: str,
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> Response:
    agent = await _require_owned_agent(session, agent_id, user)
    try:
        # Detaching a kept copy from its last agent deletes the copy.
        removed = await remove_skill_from_agent(
            session,
            agent,
            skill_id,
            detached_by_kind="user",
            telemetry=current_telemetry(),
            store=store,
        )
        revisions = (
            await _notify_agent_skills_changed(session, [agent_id]) if removed else {}
        )
        await session.commit()
    except DBAPIError as exc:
        await session.rollback()
        if _is_concurrent_write_error(exc):
            raise HTTPException(
                status_code=409,
                detail="This skill or agent changed while detaching. Try again.",
            ) from exc
        raise
    _nudge_after_commit(revisions)
    return Response(status_code=204)

"""Gateway REST routes for MVP Library skills and agent attachments."""

from __future__ import annotations

import posixpath
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import Agent, Skill, User, require_tenant_id
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_session,
    get_user_store,
)
from switch_core.management.schemas import (
    _RESERVED_SKILL_NAMES,
    _SKILL_NAME_RE,
    MAX_SKILL_BYTES,
    MAX_SKILL_EXTRA_FILES,
    MAX_SKILL_TOTAL_BYTES,
    MAX_SKILLS,
)

router = APIRouter()
_skill_store = SkillStore()


def get_skill_store() -> SkillStore:
    return _skill_store


def _validate_slug(value: str) -> str:
    slug = value.strip()
    if not _SKILL_NAME_RE.match(slug):
        raise ValueError(
            "skill short name must start with a lowercase letter or digit and "
            "contain only lowercase letters, digits, '-' or '_' (max 64 chars)"
        )
    if slug in _RESERVED_SKILL_NAMES:
        raise ValueError(f"skill short name {slug!r} is reserved")
    return slug


def _validate_content(value: str) -> str:
    if len(value.encode()) > MAX_SKILL_BYTES:
        raise ValueError(f"SKILL.md must be at most {MAX_SKILL_BYTES} bytes")
    return value


def _validate_files(value: dict[str, str] | None) -> dict[str, str] | None:
    if value is None:
        return None
    if len(value) > MAX_SKILL_EXTRA_FILES:
        raise ValueError(
            f"a skill may have at most {MAX_SKILL_EXTRA_FILES} extra files"
        )
    normalized_files: dict[str, str] = {}
    for rel_path, file_content in value.items():
        if (
            not rel_path
            or rel_path.startswith("/")
            or "\\" in rel_path
            or "\x00" in rel_path
        ):
            raise ValueError(f"invalid skill file path: {rel_path!r}")
        normalized = posixpath.normpath(rel_path)
        if (
            not normalized
            or normalized in {".", ".."}
            or normalized.startswith("../")
            or normalized.startswith("/")
            or normalized.lower() == "skill.md"
        ):
            raise ValueError(f"invalid skill file path: {rel_path!r}")
        if normalized in normalized_files:
            raise ValueError(f"duplicate skill file path: {normalized!r}")
        normalized_files[normalized] = file_content
    return normalized_files


def _check_total_bytes(content: str, files: dict[str, str]) -> None:
    total = len(content.encode()) + sum(len(v.encode()) for v in files.values())
    if total > MAX_SKILL_TOTAL_BYTES:
        raise ValueError(
            f"skill total size must be at most {MAX_SKILL_TOTAL_BYTES} bytes"
        )


class SkillAttachedAgent(BaseModel):
    id: str
    name: str
    display_name: str | None = None


class SkillSummary(BaseModel):
    id: str
    slug: str
    title: str
    description: str
    owner_id: str
    owner_name: str | None = None
    attached_agents_count: int = 0
    file_count: int = 1
    created_at: str
    updated_at: str


class SkillDetail(SkillSummary):
    content: str
    files: dict[str, str] = Field(default_factory=dict)
    attached_agents: list[SkillAttachedAgent] = Field(default_factory=list)


class SkillCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str
    title: str | None = None
    description: str = ""
    content: str
    files: dict[str, str] = Field(default_factory=dict)

    @field_validator("slug")
    @classmethod
    def _slug_ok(cls, v: str) -> str:
        return _validate_slug(v)

    @field_validator("content")
    @classmethod
    def _content_ok(cls, v: str) -> str:
        return _validate_content(v)

    @field_validator("files")
    @classmethod
    def _files_ok(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_files(v) or {}

    @model_validator(mode="after")
    def _total_ok(self) -> SkillCreateRequest:
        _check_total_bytes(self.content, self.files)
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
        return None if v is None else _validate_slug(v)

    @field_validator("content")
    @classmethod
    def _content_ok(cls, v: str | None) -> str | None:
        return None if v is None else _validate_content(v)

    @field_validator("files")
    @classmethod
    def _files_ok(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        return _validate_files(v)


def _to_summary(
    skill: Skill,
    *,
    owner_name: str | None,
    attached_agents_count: int,
    file_count: int,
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
        created_at=str(skill.created_at),
        updated_at=str(skill.updated_at),
    )


def _to_detail(
    skill: Skill,
    *,
    owner_name: str | None,
    attached_agents: list[Agent],
) -> SkillDetail:
    files = dict(skill.files) if isinstance(skill.files, dict) else {}
    return SkillDetail(
        id=skill.id,
        slug=skill.slug,
        title=skill.title,
        description=skill.description,
        owner_id=skill.owner_id,
        owner_name=owner_name,
        attached_agents_count=len(attached_agents),
        file_count=1 + len(files),
        created_at=str(skill.created_at),
        updated_at=str(skill.updated_at),
        content=skill.content,
        files=files,
        attached_agents=[
            SkillAttachedAgent(
                id=a.id, name=a.name, display_name=a.display_name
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


@router.get("/api/skills", response_model=list[SkillSummary])
async def list_skills(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> list[SkillSummary]:
    skills = await store.list_for_user(session, user.id)
    ids = [s.id for s in skills]
    counts = await store.attached_agent_counts(session, ids)
    file_counts = await store.file_counts(session, ids)
    return [
        _to_summary(
            s,
            owner_name=user.name,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
        )
        for s in skills
    ]


@router.post("/api/skills", response_model=SkillDetail, status_code=201)
async def create_skill(
    body: SkillCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillDetail:
    existing = await store.get_by_owner_slug(session, user.id, body.slug)
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"You already have a skill named '{body.slug}'",
        )
    skill = Skill(
        tenant_id=require_tenant_id(),
        slug=body.slug,
        title=(body.title or "").strip() or body.slug,
        description=body.description.strip(),
        owner_id=user.id,
        content=body.content,
        files=dict(body.files),
    )
    try:
        created = await store.create(session, skill)
        await session.commit()
        await session.refresh(created)
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"You already have a skill named '{body.slug}'",
        ) from exc
    return _to_detail(created, owner_name=user.name, attached_agents=[])


@router.get("/api/skills/{skill_id}", response_model=SkillDetail)
async def get_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
) -> SkillDetail:
    skill = await _require_owned_skill(session, store, skill_id, user)
    owner = await user_store.get(session, skill.owner_id)
    agents = await store.list_skill_agents(session, skill.id)
    return _to_detail(
        skill,
        owner_name=owner.name if owner else None,
        attached_agents=agents,
    )


@router.patch("/api/skills/{skill_id}", response_model=SkillDetail)
async def update_skill(
    skill_id: str,
    body: SkillUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> SkillDetail:
    skill = await _require_owned_skill(session, store, skill_id, user)
    next_content = body.content if body.content is not None else skill.content
    next_files = (
        body.files
        if body.files is not None
        else (dict(skill.files) if isinstance(skill.files, dict) else {})
    )
    try:
        _check_total_bytes(next_content, next_files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if body.slug is not None and body.slug != skill.slug:
        clash = await store.get_by_owner_slug(session, user.id, body.slug)
        if clash is not None and clash.id != skill.id:
            raise HTTPException(
                status_code=409,
                detail=f"You already have a skill named '{body.slug}'",
            )
    next_title = (
        (body.title.strip() or (body.slug or skill.slug))
        if body.title is not None
        else None
    )
    next_desc = body.description.strip() if body.description is not None else None
    try:
        updated = await store.update_fields(
            session,
            skill.id,
            slug=body.slug,
            title=next_title,
            description=next_desc,
            content=body.content,
            files=body.files,
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"You already have a skill named '{body.slug}'",
        ) from exc
    agents = await store.list_skill_agents(session, updated.id)
    return _to_detail(updated, owner_name=user.name, attached_agents=agents)


@router.delete("/api/skills/{skill_id}", status_code=204)
async def delete_skill(
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> Response:
    skill = await _require_owned_skill(session, store, skill_id, user)
    await store.delete(session, skill.id)
    await session.commit()
    return Response(status_code=204)


@router.get("/api/agents/{agent_id}/skills", response_model=list[SkillSummary])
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
    return [
        _to_summary(
            s,
            owner_name=user.name if s.owner_id == user.id else None,
            attached_agents_count=counts.get(s.id, 0),
            file_count=1 + (len(s.files) if isinstance(s.files, dict) else 0),
        )
        for s in skills
    ]


@router.post(
    "/api/agents/{agent_id}/skills/{skill_id}",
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
    await _require_owned_agent(session, agent_store, agent_id, user)
    skill = await _require_owned_skill(session, store, skill_id, user)
    existing = await store.list_agent_skills(session, agent_id)
    already = any(s.id == skill.id for s in existing)
    if not already and len(existing) >= MAX_SKILLS:
        raise HTTPException(
            status_code=422,
            detail=f"An agent can have at most {MAX_SKILLS} skills attached",
        )
    await store.attach_to_agent(session, agent_id, skill.id)
    await session.commit()
    counts = await store.attached_agent_counts(session, [skill.id])
    return _to_summary(
        skill,
        owner_name=user.name,
        attached_agents_count=counts.get(skill.id, 0),
        file_count=1 + (len(skill.files) if isinstance(skill.files, dict) else 0),
    )


@router.delete("/api/agents/{agent_id}/skills/{skill_id}", status_code=204)
async def detach_skill_from_agent(
    agent_id: str,
    skill_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    store: Annotated[SkillStore, Depends(get_skill_store)],
) -> Response:
    await _require_owned_agent(session, agent_store, agent_id, user)
    await store.detach_from_agent(session, agent_id, skill_id)
    await session.commit()
    return Response(status_code=204)

"""Gateway REST routes for MVP Library skills and agent attachments."""

from __future__ import annotations

from typing import Annotated, Protocol

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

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
from switch_core.skill_validation import (
    MAX_SKILLS,
    extract_frontmatter_description,
    extract_frontmatter_name,
    render_skill_markdown,
    validate_skill_content,
    validate_skill_description,
    validate_skill_files,
    validate_skill_name,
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
    created_at: str
    updated_at: str


class SkillDetail(SkillSummary):
    content: str
    files: dict[str, str] = Field(default_factory=dict)
    attached_agents: list[SkillAttachedAgent] = Field(default_factory=list)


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

    @field_validator("files")
    @classmethod
    def _files_ok(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        return validate_skill_files(v, strict=True)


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


def _to_detail(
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
        created_at=str(skill.created_at),
        updated_at=str(skill.updated_at),
        content=bundle.content,
        files=dict(bundle.files),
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
    skill = Skill(
        tenant_id=require_tenant_id(),
        slug=body.slug,
        title=(body.title or "").strip() or body.slug,
        description=description,
        owner_id=user.id,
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
    return _to_detail(created, owner_name=user.name, attached_agents=[])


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
    return _to_detail(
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
    try:
        updated = await store.update_fields(
            session,
            skill.id,
            slug=next_slug if next_slug != skill.slug else None,
            title=next_title,
            description=next_desc if next_desc != skill.description else None,
            content=next_content if content_changed else None,
            files=body.files,
        )
        agents = await store.list_skill_agents(session, updated.skill.id)
        revisions = await _notify_agent_skills_changed(session, [a.id for a in agents])
        await session.commit()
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
    return _to_detail(
        updated, owner_name=user.name, attached_agents=agents, skill_support=support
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
    await _require_owned_agent(session, agent_store, agent_id, user)
    skills = await store.list_agent_skills(session, agent_id)
    ids = [s.id for s in skills]
    counts = await store.attached_agent_counts(session, ids)
    file_counts = await store.file_counts(session, ids)
    return [
        _to_summary(
            s,
            owner_name=user.name if s.owner_id == user.id else None,
            attached_agents_count=counts.get(s.id, 0),
            file_count=file_counts.get(s.id, 1),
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
    await _require_owned_agent(session, agent_store, agent_id, user)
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
    revisions = await _notify_agent_skills_changed(session, [agent_id]) if added else {}
    await session.commit()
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

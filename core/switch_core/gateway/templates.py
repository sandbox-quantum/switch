"""The template registry's HTTP surface.

Two rules shape the whole of this module. A stored document is returned exactly
as it arrived — nothing here parses, validates or reformats it — and the
catalogue is shared, so ownership decides who may change a template rather than
who may see it.

"Shared" means shared within the tenant. Nothing here says so, and that is
deliberate: row-level security draws that boundary in the database, and a
second copy of it in these queries would be a second answer to a question
already answered — agreeing right up until the day it did not.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Sequence
from functools import lru_cache
from typing import Annotated, Any, NamedTuple

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_templates import TemplateCounts, template_counts
from switch_core.authz import (
    Action,
    Principal,
    can,
    can_manage,
    require,
    require_manage,
    validate_visibility_pair,
)
from switch_core.config import SwitchConfig
from switch_core.content_disposition import UNTRUSTED_FILE_CSP, content_disposition
from switch_core.db.models import Template, User, require_tenant_id
from switch_core.db.stores.template_store import (
    KEEP,
    TemplateListing,
    TemplateNameTaken,
    TemplateRuns,
    TemplateStore,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import (
    caller_principal,
    get_current_user,
    get_tenant_is_admin,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_config,
    get_room_yaml_service,
    get_session,
    get_template_store,
    get_user_store,
)
from switch_core.gateway.schemas import (
    TemplateCreateRequest,
    TemplateDeleteResponse,
    TemplateDetail,
    TemplateFinding,
    TemplateRunRecorded,
    TemplateSummary,
    TemplateUpdateRequest,
    TemplateValidateRequest,
    TemplateValidateResponse,
)
from switch_core.official_templates import (
    OfficialTemplate,
    is_official,
    matches,
    official_template,
    official_templates,
    slug_of,
)
from switch_core.rooms_yaml import RoomReader, RoomYamlService
from switch_core.telemetry import emit_safely
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.snapshot import normalise_template_kind
from switch_core.telemetry.templates import template_of_run
from switch_core.template_installs import vouched_source
from switch_core.template_lint import lint_template
from switch_core.template_skills import (
    SkillPlanStatus,
    build_template_skill_plan,
    extract_agent_skills_for_preview,
)
from switch_core.template_v2 import is_v2_text

router = APIRouter()

logger = logging.getLogger(__name__)


def _size_bytes(content: str) -> int:
    """What the document weighs on the wire, not how many characters it has."""
    return len(content.encode("utf-8"))


def _counts_or_none(template_id: str, content: str) -> TemplateCounts | None:
    """What a document creates, or None for one that does not parse: a card
    without counts, and a warning, rather than a catalogue that fails to
    list."""
    try:
        return template_counts(content)
    except ValueError as e:
        logger.warning(
            "Template %s does not parse, so it is listed without counts: %s",
            template_id,
            e,
        )
        return None


# What a stored template creates follows from its document, and a document
# changes only with its revision, so each revision is parsed once in this
# process: a listing reads only the documents it has not counted yet, rather
# than every document in the catalogue every time (see `TemplateListing`).
_COUNTED_REVISIONS = 4096
_counted: OrderedDict[tuple[str, int], TemplateCounts | None] = OrderedDict()


def _revision_counts(
    template_id: str, version: int, content: str
) -> TemplateCounts | None:
    key = (template_id, version)
    if key not in _counted:
        _counted[key] = _counts_or_none(template_id, content)
        while len(_counted) > _COUNTED_REVISIONS:
            _counted.popitem(last=False)
    _counted.move_to_end(key)
    return _counted[key]


async def _stored_counts(
    session: AsyncSession, store: TemplateStore, rows: Sequence[TemplateListing]
) -> dict[str, TemplateCounts | None]:
    """Each listed template's counts, by id, reading the documents of only
    those whose revision has not been counted."""
    counts = {
        row.id: _counted[(row.id, row.version)]
        for row in rows
        if (row.id, row.version) in _counted
    }
    unread = [row.id for row in rows if row.id not in counts]
    for template_id, version, content in await store.documents(session, unread):
        counts[template_id] = _revision_counts(template_id, version, content)
    return counts


@lru_cache(maxsize=64)
def _official_counts(template_id: str, content: str) -> TemplateCounts | None:
    """By content as well as id: one official id serves a different
    document with agent management on and off."""
    return _counts_or_none(template_id, content)


def _summary(
    row: TemplateListing,
    owner: TemplateOwner,
    principal: Principal,
    runs: TemplateRuns | None,
    counts: TemplateCounts | None,
) -> TemplateSummary:
    return TemplateSummary(
        id=row.id,
        owner_id=row.owner_id,
        owner_name=owner.name,
        owner_in_workspace=owner.in_workspace,
        name=row.name,
        description=row.description,
        kind=row.kind,
        use_case=row.use_case,  # type: ignore[arg-type]
        agent_count=counts.agents if counts else None,
        room_count=counts.rooms if counts else None,
        read_visibility=row.read_visibility,
        write_visibility=row.write_visibility,
        can_edit=can(principal, "write", row),
        can_manage=can_manage(principal, row.owner_id),
        run_blocked_reason=None,
        run_count=runs.count if runs else 0,
        last_run_at=runs.last_run_at if runs else None,
        version=row.version,
        size_bytes=row.size_bytes,
        created_at=str(row.created_at),
        updated_at=str(row.updated_at),
    )


def _official_detail(
    template: OfficialTemplate, is_admin: bool, runs: TemplateRuns | None
) -> TemplateDetail:
    counts = _official_counts(template.id, template.content)
    return TemplateDetail(
        id=template.id,
        owner_id=None,
        owner_name="Switch",
        owner_in_workspace=False,
        name=template.name,
        description=template.description,
        kind=template.kind,
        use_case=template.use_case,
        agent_count=counts.agents if counts else None,
        room_count=counts.rooms if counts else None,
        read_visibility=template.read_visibility,
        write_visibility=template.write_visibility,
        official=True,
        can_edit=False,
        # A workspace admin may remove it from the workspace, nothing more.
        can_manage=template.removable and is_admin,
        run_blocked_reason=template.run_blocked_reason,
        run_count=runs.count if runs else 0,
        last_run_at=runs.last_run_at if runs else None,
        version=template.version,
        size_bytes=_size_bytes(template.content),
        created_at="",
        updated_at="",
        content=template.content,
    )


async def _official_or_none(
    template_id: str, session: AsyncSession, store: TemplateStore
) -> OfficialTemplate | None:
    """The official template an ``official:`` id names, or a 404 for one
    this release does not ship or this workspace removed; None for any
    other id."""
    if not is_official(template_id):
        return None
    template = official_template(template_id)
    if template is None or slug_of(template_id) in await store.hidden_official_slugs(
        session
    ):
        raise HTTPException(
            status_code=404, detail=f"Template not found: {template_id}"
        )
    return template


async def readable_template(
    template_id: str,
    session: AsyncSession,
    store: TemplateStore,
    user: User,
    is_admin: bool,
) -> Template | OfficialTemplate:
    """A template the caller may read, official or saved; 404 otherwise."""
    official = await _official_or_none(template_id, session, store)
    if official is not None:
        return official
    return await _load_for("read", session, store, template_id, user, is_admin)


def _refuse_official(template_id: str) -> None:
    if is_official(template_id):
        raise HTTPException(
            status_code=403,
            detail=(
                "This template comes with Switch, so nobody can change or delete it. "
                "Save your own copy under another name to change it."
            ),
        )


def _detail(
    template: Template,
    owner: TemplateOwner,
    principal: Principal,
    runs: TemplateRuns | None,
) -> TemplateDetail:
    counts = _revision_counts(template.id, template.version, template.content)
    return TemplateDetail(
        id=template.id,
        owner_id=template.owner_id,
        owner_name=owner.name,
        owner_in_workspace=owner.in_workspace,
        name=template.name,
        description=template.description,
        kind=template.kind,
        use_case=template.use_case,  # type: ignore[arg-type]
        agent_count=counts.agents if counts else None,
        room_count=counts.rooms if counts else None,
        read_visibility=template.read_visibility,
        write_visibility=template.write_visibility,
        can_edit=can(principal, "write", template),
        can_manage=can_manage(principal, template.owner_id),
        run_blocked_reason=None,
        run_count=runs.count if runs else 0,
        last_run_at=runs.last_run_at if runs else None,
        version=template.version,
        size_bytes=_size_bytes(template.content),
        created_at=str(template.created_at),
        updated_at=str(template.updated_at),
        content=template.content,
    )


async def _runs_of(
    session: AsyncSession, store: TemplateStore, template_id: str
) -> TemplateRuns | None:
    return (await store.run_stats(session, [template_id])).get(template_id)


class TemplateOwner(NamedTuple):
    """Who owns a template, as its pages name them: their name, and whether
    they are still in the workspace to change it."""

    name: str | None
    in_workspace: bool


async def _owners(
    session: AsyncSession, user_store: UserStore, owner_ids: set[str]
) -> dict[str, TemplateOwner]:
    names = await user_store.names_by_id(session, owner_ids)
    staying = await user_store.on_roster(session, require_tenant_id(), owner_ids)
    return {
        owner_id: TemplateOwner(names.get(owner_id), owner_id in staying)
        for owner_id in owner_ids
    }


async def _owner(
    session: AsyncSession, user_store: UserStore, owner_id: str
) -> TemplateOwner:
    return (await _owners(session, user_store, {owner_id}))[owner_id]


def _require_storable(content: str) -> None:
    """Refuse a document no consumer could ever provision.

    Only the checker's blocking findings — not YAML, empty, not a mapping —
    are refused here. Everything else it says is advice the caller is free to
    ignore, because the format keeps moving and this check has been wrong
    about a valid document before.

    Enforced on the API rather than only in the form, so the two cannot
    disagree and a `curl` cannot walk past a rule the dashboard applies.
    """
    result = lint_template(content)
    if result.blocked:
        raise HTTPException(
            status_code=422,
            detail="; ".join(f.message for f in result.errors if f.blocking),
        )


def _require_within_size_limit(content: str, config: SwitchConfig) -> None:
    size = _size_bytes(content)
    if size > config.template_max_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Template is {size} bytes, over the {config.template_max_bytes}-byte "
                "limit."
            ),
        )


async def _load_for(
    action: Action,
    session: AsyncSession,
    store: TemplateStore,
    template_id: str,
    user: User,
    is_admin: bool,
) -> Template:
    """Fetch a template, refusing unless the caller may ``action`` it.

    A private template the caller may not read is reported as not found,
    so the listing and the detail route agree on what exists for them.
    """
    template = await store.get(session, template_id)
    if template is None:
        raise HTTPException(
            status_code=404, detail=f"Template not found: {template_id}"
        )
    principal = caller_principal(user, is_admin)
    try:
        require(principal, "read", template)
    except PermissionError as e:
        raise HTTPException(
            status_code=404, detail=f"Template not found: {template_id}"
        ) from e
    if action != "read":
        try:
            require(principal, action, template)
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
    return template


def _require_visibility(read_visibility: str, write_visibility: str) -> None:
    try:
        validate_visibility_pair(read_visibility, write_visibility)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@router.get("/templates")
async def list_templates(
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    q: Annotated[str | None, Query()] = None,
    kind: Annotated[str | None, Query()] = None,
    owner_id: Annotated[str | None, Query()] = None,
) -> list[TemplateSummary]:
    """Browse the catalogue. `q` matches name or description, case-insensitively."""
    rows = await template_store.list_all(
        session,
        viewer=caller_principal(user, is_admin),
        query=q,
        kind=kind,
        owner_id=owner_id,
    )
    owners = await _owners(session, user_store, {r.owner_id for r in rows})
    principal = caller_principal(user, is_admin)
    # The ones that come with Switch first, as nobody's own.
    hidden = await template_store.hidden_official_slugs(session)
    shipped = (
        []
        if owner_id
        else [
            t
            for t in official_templates()
            if matches(t, q, kind) and slug_of(t.id) not in hidden
        ]
    )
    runs = await template_store.run_stats(
        session, [t.id for t in shipped] + [r.id for r in rows]
    )
    counts = await _stored_counts(session, template_store, rows)
    official = [
        TemplateSummary(
            **_official_detail(t, is_admin, runs.get(t.id)).model_dump(
                exclude={"content"}
            )
        )
        for t in shipped
    ]
    return official + [
        _summary(r, owners[r.owner_id], principal, runs.get(r.id), counts.get(r.id))
        for r in rows
    ]


@router.post("/templates", status_code=201)
async def create_template(
    req: TemplateCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> TemplateDetail:
    _require_within_size_limit(req.content, config)
    _require_storable(req.content)
    _require_visibility(req.read_visibility, req.write_visibility)
    try:
        template = await template_store.create(
            session,
            Template(
                owner_id=user.id,
                name=req.name,
                description=req.description,
                kind=req.kind,
                content=req.content,
                use_case=req.use_case,
                read_visibility=req.read_visibility,
                write_visibility=req.write_visibility,
            ),
        )
    except TemplateNameTaken as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    await session.commit()
    # What the template provisions, not what it is called. A template that
    # brings rooms and agents with it is a different thing from one that
    # carries neither, and that shape is reportable where the name is not.
    emit_safely(
        current_telemetry(),
        "template_created",
        {"template_kind": normalise_template_kind(req.kind)},
    )
    return _detail(
        template,
        await _owner(session, user_store, user.id),
        caller_principal(user, is_admin),
        None,
    )


@router.post("/templates/validate")
async def validate_template(
    req: TemplateValidateRequest,
    _user: Annotated[User, Depends(get_current_user)],
) -> TemplateValidateResponse:
    """Check a document without storing it.

    Declared above `/templates/{template_id}` so the literal path wins; FastAPI
    matches in declaration order and would otherwise read "validate" as an id.

    Advisory by design. It never asks whether this is a room, a group or
    something newer — the registry holds documents in shapes this server may
    not know, and upload does not consult this at all.
    """
    result = lint_template(req.content)
    return TemplateValidateResponse(
        ok=result.ok,
        blocked=result.blocked,
        errors=[
            TemplateFinding(
                code=f.code,
                message=f.message,
                subject=f.subject,
                blocking=f.blocking,
            )
            for f in result.errors
        ],
        warnings=[
            TemplateFinding(
                code=f.code,
                message=f.message,
                subject=f.subject,
                blocking=f.blocking,
            )
            for f in result.warnings
        ],
    )


@router.get("/templates/{template_id}")
async def get_template(
    template_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> TemplateDetail:
    official = await _official_or_none(template_id, session, template_store)
    if official is not None:
        return _official_detail(
            official, is_admin, await _runs_of(session, template_store, template_id)
        )
    template = await _load_for(
        "read", session, template_store, template_id, user, is_admin
    )
    return _detail(
        template,
        await _owner(session, user_store, template.owner_id),
        caller_principal(user, is_admin),
        await _runs_of(session, template_store, template_id),
    )


@router.get("/templates/{template_id}/content", response_model=None)
async def get_template_content(
    template_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> Response:
    """The stored document itself, byte for byte, with no envelope around it."""
    template: Template | OfficialTemplate | None = await _official_or_none(
        template_id, session, template_store
    )
    if template is None:
        template = await _load_for(
            "read", session, template_store, template_id, user, is_admin
        )
    return Response(
        content=template.content.encode("utf-8"),
        media_type="application/x-yaml",
        headers={
            "Content-Disposition": content_disposition(
                "attachment", f"{template.name}.yaml", "template"
            ),
            # The bytes are whatever someone uploaded, so a browser must not be
            # talked into sniffing them into something it will render.
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": UNTRUSTED_FILE_CSP,
        },
    )


class TemplatePreviewRequest(BaseModel):
    """Optional template document, inputs, and filled slots for previewing a template's skill plan."""

    model_config = ConfigDict(extra="forbid")
    template: str | None = None
    inputs: dict[str, Any] | None = None
    filled: dict[str, str] = Field(default_factory=dict)


class SkillPlanRowResponse(BaseModel):
    slug: str
    status: SkillPlanStatus
    suggested_slug: str | None = None
    existing_skill_id: str | None = None


class AgentSkillPlanResponse(BaseModel):
    agent_slot: str
    agent_name: str
    skills: list[SkillPlanRowResponse] = Field(default_factory=list)


class TemplatePreviewResponse(BaseModel):
    skill_plan: list[AgentSkillPlanResponse] = Field(default_factory=list)
    waiting_for_inputs: bool = False


@router.post("/templates/{template_id}/preview", response_model=TemplatePreviewResponse)
async def preview_template(
    template_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    rooms_yaml: Annotated[RoomYamlService, Depends(get_room_yaml_service)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    body: TemplatePreviewRequest | None = None,
) -> TemplatePreviewResponse:
    """Preview which skills a template will attach or import for the current user."""
    template: Template | OfficialTemplate | None = await _official_or_none(
        template_id, session, template_store
    )
    if template is None:
        template = await _load_for(
            "read", session, template_store, template_id, user, is_admin
        )
    document = body.template if body is not None and body.template else template.content
    source = vouched_source(document, template)
    is_v2_doc = is_v2_text(document)
    # v1 runs use /rooms/from-template (template_id=None), so preview matches that rule.
    effective_template_id = (
        None if (source is None or not is_v2_doc) else source.template_id
    )
    raw_inputs = dict(body.inputs) if body is not None and body.inputs else {}
    filled = dict(body.filled) if body is not None and body.filled else {}
    try:
        resolved_inputs = (
            await rooms_yaml.resolve_defaults(
                document,
                raw_inputs,
                reader=RoomReader(caller_principal(user, is_admin)),
            )
            or {}
            if is_v2_doc
            else raw_inputs
        )
        builtins = await rooms_yaml.builtins_for(
            user_id=user.id,
            name=user.name,
            email=user.email,
            text=document,
            inputs=resolved_inputs,
        )
        waiting_for_inputs, agent_skills = extract_agent_skills_for_preview(
            document,
            inputs=resolved_inputs,
            filled=filled,
            builtins=builtins,
        )
        if waiting_for_inputs:
            return TemplatePreviewResponse(skill_plan=[], waiting_for_inputs=True)
        if not agent_skills:
            return TemplatePreviewResponse(skill_plan=[], waiting_for_inputs=False)
        plans = await build_template_skill_plan(
            session,
            owner_id=user.id,
            template_id=effective_template_id,
            template_slug=template.name,
            agent_skills=agent_skills,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return TemplatePreviewResponse(
        skill_plan=[
            AgentSkillPlanResponse(
                agent_slot=p.agent_slot,
                agent_name=p.agent_name,
                skills=[
                    SkillPlanRowResponse(
                        slug=row.slug,
                        status=row.status,
                        suggested_slug=row.suggested_slug,
                        existing_skill_id=row.existing_skill_id,
                    )
                    for row in p.skills
                ],
            )
            for p in plans
        ],
        waiting_for_inputs=False,
    )


@router.post("/templates/{template_id}/runs", status_code=201)
async def record_template_run(
    template_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> TemplateRunRecorded:
    """Count a run of a template the caller may read, as Switch Console
    reports once a whole run has succeeded, however it ran: through the
    server or with agents it made itself. It is refused, as not found, for a
    template the caller could not have run.

    Nothing checks that a run happened, so a person's report is believed at
    most once per template in ``REPORTED_RUN_WINDOW``, and not at all within
    that window of a run the server counted for them itself
    (``from-template-document`` with the template's id), which Console
    reports as well. ``counted`` says whether this one was."""
    await readable_template(template_id, session, template_store, user, is_admin)
    counted = await template_store.record_reported_run(session, template_id, user.id)
    await session.commit()
    if counted:
        # A run Switch Console made itself, believed as it is counted above.
        emit_safely(
            current_telemetry(),
            "template_run",
            {
                "template": template_of_run(template_id),
                "run_by_kind": "user",
                "ran_on": "client",
                "room_count": None,
                "agent_count": None,
            },
        )
    return TemplateRunRecorded(
        template_id=template_id,
        run_count=await template_store.run_count(session, template_id),
        counted=counted,
    )


@router.patch("/templates/{template_id}")
async def patch_template(
    template_id: str,
    req: TemplateUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> TemplateDetail:
    _refuse_official(template_id)
    current = await _load_for(
        "write", session, template_store, template_id, user, is_admin
    )
    principal = caller_principal(user, is_admin)
    changes_access = req.read_visibility is not None or req.write_visibility is not None
    if changes_access:
        # Who may see or change a template is decided by its owner or an
        # admin, not by an editor: an open template must not be closed, or
        # opened wider, by someone who may only edit its document.
        try:
            require_manage(principal, current.owner_id)
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
        _require_visibility(
            current.read_visibility
            if req.read_visibility is None
            else req.read_visibility,
            current.write_visibility
            if req.write_visibility is None
            else req.write_visibility,
        )

    def still_allowed(locked: Template) -> None:
        # Checked again on the locked row: the owner may have closed the
        # template since the check above.
        require(principal, "write", locked)
        if changes_access:
            require_manage(principal, locked.owner_id)

    if req.content is not None:
        # Not held across linting (up to 1 MiB of YAML); the update re-checks under lock.
        await session.commit()
        _require_within_size_limit(req.content, config)
        _require_storable(req.content)
    try:
        template = await template_store.update_fields(
            session,
            template_id,
            name=req.name,
            description=req.description,
            kind=req.kind,
            content=req.content,
            use_case=req.use_case if "use_case" in req.model_fields_set else KEEP,
            read_visibility=req.read_visibility,
            write_visibility=req.write_visibility,
            guard=still_allowed,
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except TemplateNameTaken as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        # The row was there for the ownership check a moment ago, so this is a
        # delete that landed in between — gone, not in conflict.
        raise HTTPException(status_code=404, detail=str(e)) from e
    await session.commit()
    return _detail(
        template,
        await _owner(session, user_store, template.owner_id),
        caller_principal(user, is_admin),
        await _runs_of(session, template_store, template_id),
    )


@router.delete("/templates/{template_id}")
async def delete_template(
    template_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> TemplateDeleteResponse:
    if is_official(template_id):
        return await _remove_official(
            template_id, session, template_store, user, is_admin
        )
    template = await _load_for(
        "delete", session, template_store, template_id, user, is_admin
    )
    kind, age = normalise_template_kind(template.kind), age_days(template.created_at)
    try:
        await template_store.delete(session, template_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    await session.commit()
    emit_safely(
        current_telemetry(),
        "template_deleted",
        {"template_kind": kind, "age_days": age},
    )
    return TemplateDeleteResponse(deleted_id=template_id)


async def _remove_official(
    template_id: str,
    session: AsyncSession,
    store: TemplateStore,
    user: User,
    is_admin: bool,
) -> TemplateDeleteResponse:
    """Remove an official template from this workspace, for an admin. It stays
    on every other workspace, and nothing made from it changes."""
    official = official_template(template_id)
    if official is None:
        raise HTTPException(
            status_code=404, detail=f"Template not found: {template_id}"
        )
    if not official.removable:
        _refuse_official(template_id)
    if not is_admin:
        raise HTTPException(
            status_code=403,
            detail=(
                "This template comes with Switch. Only a workspace admin can "
                "remove it from the workspace."
            ),
        )
    await store.hide_official(session, slug_of(template_id), user.id)
    await session.commit()
    return TemplateDeleteResponse(deleted_id=template_id)

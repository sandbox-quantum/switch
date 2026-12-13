"""Gateway HTTP surface for Switch Workflows (`/gateway/workflows/*`).

Every route delegates directly to `WorkflowService` (`app.state.workflow_service`)
so Gateway UI clicks and Switch Buddy MCP tools share the exact same service
layer, optimistic locking, ceiling checks, and sandbox/live guards.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import User
from switch_core.gateway.auth import (
    caller_principal,
    get_current_user,
    get_tenant_is_admin,
)
from switch_core.gateway.dependencies import get_session
from switch_core.workflows.models import (
    ConnectorTier,
    RoomChannelBinding,
    SandboxEventResult,
    SandboxSweepResult,
    WorkflowDetailView,
    WorkflowPromoteResult,
    WorkflowSpec,
    WorkflowSpecPatch,
    WorkflowSummaryView,
)
from switch_core.workflows.service import WorkflowError, WorkflowService

router = APIRouter()


def get_workflow_service(request: Request) -> WorkflowService:
    return request.app.state.workflow_service  # type: ignore[no-any-return]


def workflow_error_response(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, WorkflowError)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.message,
            "code": exc.code,
            **exc.extra,
        },
    )


class WorkflowCreateRequest(BaseModel):
    spec: WorkflowSpec
    source_template_id: str | None = None


class WorkflowPatchRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    patch: WorkflowSpecPatch


class WorkflowConnectorUpdateRequest(BaseModel):
    tier: ConnectorTier
    scope: str | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class SandboxEventRequest(BaseModel):
    room_key: str = Field(min_length=1)
    body: str = Field(min_length=1)
    reaction: str | None = None


class WorkflowPromoteRequest(BaseModel):
    channel_bindings: dict[str, RoomChannelBinding] = Field(default_factory=dict)
    save_as_template: bool = False
    template_name: str | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class WorkflowApplyToLiveRequest(BaseModel):
    expected_live_revision: int | None = Field(default=None, ge=1)


@router.post("", status_code=201)
async def create_workflow(
    req: WorkflowCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    principal = caller_principal(user, is_admin)
    return await service.create_draft(
        session,
        user=user,
        spec=req.spec,
        source_template_id=req.source_template_id,
        is_admin=principal.is_admin,
        is_operator=principal.is_operator,
    )


@router.get("")
async def list_workflows(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    include_archived: bool = Query(default=False),
) -> list[WorkflowSummaryView]:
    return await service.list_workflows(
        session, user=user, include_archived=include_archived
    )


@router.get("/{workflow_id}")
async def get_workflow(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    return await service.get_workflow(session, workflow_id=workflow_id, user=user)


@router.patch("/{workflow_id}")
async def patch_workflow(
    workflow_id: str,
    req: WorkflowPatchRequest,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    principal = caller_principal(user, is_admin)
    return await service.update_spec(
        session,
        workflow_id=workflow_id,
        user=user,
        expected_revision=req.expected_revision,
        patch=req.patch,
        is_admin=principal.is_admin,
        is_operator=principal.is_operator,
    )


@router.delete("/{workflow_id}")
async def archive_workflow(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowSummaryView:
    return await service.archive_workflow(session, workflow_id=workflow_id, user=user)


@router.put("/{workflow_id}/rooms/{room_key}/connectors/{service_slug}")
async def set_workflow_connector(
    workflow_id: str,
    room_key: str,
    service_slug: str,
    req: WorkflowConnectorUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    return await service.set_connector(
        session,
        workflow_id=workflow_id,
        user=user,
        room_key=room_key,
        service=service_slug,
        tier=req.tier,
        scope=req.scope,
        expected_revision=req.expected_revision,
    )


@router.post("/{workflow_id}/sandbox/events", status_code=201)
async def inject_sandbox_event(
    workflow_id: str,
    req: SandboxEventRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> SandboxEventResult:
    return await service.inject_sandbox_event(
        session,
        workflow_id=workflow_id,
        user=user,
        room_key=req.room_key,
        body=req.body,
        reaction=req.reaction,
    )


@router.post("/{workflow_id}/sandbox/sweep")
async def sweep_workflow_sandbox(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> SandboxSweepResult:
    return await service.sweep_sandbox(session, workflow_id=workflow_id, user=user)


@router.post("/{workflow_id}/promote")
async def promote_workflow(
    workflow_id: str,
    req: WorkflowPromoteRequest,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowPromoteResult:
    principal = caller_principal(user, is_admin)
    return await service.promote(
        session,
        workflow_id=workflow_id,
        user=user,
        channel_bindings=req.channel_bindings,
        save_as_template=req.save_as_template,
        template_name=req.template_name,
        expected_revision=req.expected_revision,
        is_operator=principal.is_operator,
    )


@router.post("/{workflow_id}/fork-sandbox", status_code=201)
async def fork_workflow_sandbox(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    principal = caller_principal(user, is_admin)
    return await service.fork_sandbox(
        session,
        workflow_id=workflow_id,
        user=user,
        is_admin=principal.is_admin,
        is_operator=principal.is_operator,
    )


@router.post("/{workflow_id}/apply-to-live")
async def apply_workflow_fork_to_live(
    workflow_id: str,
    req: WorkflowApplyToLiveRequest,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    principal = caller_principal(user, is_admin)
    return await service.apply_to_live(
        session,
        fork_workflow_id=workflow_id,
        user=user,
        expected_live_revision=req.expected_live_revision,
        is_admin=principal.is_admin,
        is_operator=principal.is_operator,
    )

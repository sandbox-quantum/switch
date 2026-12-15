"""Gateway HTTP surface for Switch Workflows (`/gateway/workflows/*`).

Every route delegates directly to `WorkflowService` (`app.state.workflow_service`)
so Gateway UI clicks and Switch Buddy MCP tools share the exact same service
layer, optimistic locking, ceiling checks, and sandbox/live guards.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.connections.broker import (
    ServiceBroker,
    ServiceError,
    get_service_broker,
)
from switch_core.db.models import User
from switch_core.gateway.auth import (
    caller_principal,
    get_current_user,
    get_tenant_is_admin,
)
from switch_core.gateway.dependencies import get_protocol, get_session
from switch_core.workflows.compiler import parse_imported_workflow_yaml
from switch_core.workflows.models import (
    ConnectorTier,
    RoomChannelBinding,
    SandboxAgentsProvisionResult,
    SandboxEventResult,
    SandboxSweepResult,
    WorkflowConnectorResourceItem,
    WorkflowConnectorResourcesView,
    WorkflowDetailView,
    WorkflowExportView,
    WorkflowPromoteResult,
    WorkflowSpec,
    WorkflowSpecPatch,
    WorkflowSummaryView,
)
from switch_core.workflows.service import WorkflowError, WorkflowService
from switch_core.workflows.starters import WorkflowStarterView, list_workflow_starters

router = APIRouter()


def get_workflow_service(request: Request) -> WorkflowService:
    return request.app.state.workflow_service  # type: ignore[no-any-return]


def get_optional_service_broker(request: Request) -> ServiceBroker | None:
    broker = getattr(request.app.state, "service_broker", None)
    return broker if isinstance(broker, ServiceBroker) else None


_workflow_management: Any = None


def set_workflow_management(service: Any) -> None:
    """Register the management service for workflow routes without importing management from core."""
    global _workflow_management
    _workflow_management = service


def get_optional_management(request: Request) -> Any | None:
    mgmt = getattr(request.app.state, "management", None)
    return mgmt if mgmt is not None else _workflow_management


def get_required_management(request: Request) -> Any:
    mgmt = get_optional_management(request)
    if mgmt is None:
        raise HTTPException(
            status_code=503,
            detail="Agent management is not enabled.",
        )
    return mgmt


def get_optional_protocol(request: Request) -> AgentCore | None:
    try:
        proto = get_protocol()
        if isinstance(proto, AgentCore):
            return proto
    except KeyError:
        pass
    fallback = getattr(request.app.state, "protocol", None)
    return fallback if isinstance(fallback, AgentCore) else None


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


class WorkflowImportRequest(BaseModel):
    yaml_text: str = Field(min_length=1, max_length=262_144)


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


class SandboxAgentsProvisionRequest(BaseModel):
    controller_id: str | None = None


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


@router.get("/starters")
async def list_starters(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> list[WorkflowStarterView]:
    builtin = list(list_workflow_starters())
    saved = await service.list_saved_workflow_templates(session, user=user)
    return [*builtin, *saved]


@router.post("/import", status_code=201)
async def import_workflow_yaml(
    req: WorkflowImportRequest,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    try:
        spec = parse_imported_workflow_yaml(req.yaml_text)
    except Exception as exc:
        raise WorkflowError(
            str(exc), status_code=422, code="invalid_workflow_yaml"
        ) from exc
    principal = caller_principal(user, is_admin)
    return await service.create_draft(
        session,
        user=user,
        spec=spec,
        source_template_id="imported",
        is_admin=principal.is_admin,
        is_operator=principal.is_operator,
    )


@router.get("/connectors/{service_slug}/resources")
async def list_workflow_connector_resources(
    service_slug: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> WorkflowConnectorResourcesView:
    try:
        result = await broker.list_grant_resources(
            session, owner_id=user.id, service=service_slug
        )
    except ServiceError as exc:
        raise WorkflowError(
            exc.message, status_code=exc.status_code, code=exc.code
        ) from exc
    if result is None:
        return WorkflowConnectorResourcesView(
            service=service_slug,
            resource_kind="account",
            resource_label=None,
            single_group_only=False,
            items=[],
        )
    items: list[WorkflowConnectorResourceItem] = []
    for group in result.groups:
        for item in group.items:
            items.append(
                WorkflowConnectorResourceItem(
                    id=item.id, label=item.label, group=group.label
                )
            )
    raw_kind = (result.resource_kind or "").strip()
    resource_label = (
        raw_kind.replace("_", " ").replace("-", " ").title()
        if raw_kind and raw_kind.lower() != "account"
        else None
    )
    single_group_only = result.resource_key == "repositories" and len(result.groups) > 0
    return WorkflowConnectorResourcesView(
        service=service_slug,
        resource_kind=result.resource_kind,
        resource_label=resource_label,
        single_group_only=single_group_only,
        items=items,
        hint=result.hint,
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
    broker: Annotated[ServiceBroker | None, Depends(get_optional_service_broker)],
    management: Annotated[Any | None, Depends(get_optional_management)],
    protocol: Annotated[AgentCore | None, Depends(get_optional_protocol)],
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
        broker=broker,
        management=management,
        protocol=protocol,
    )


@router.delete("/{workflow_id}")
async def archive_workflow(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    broker: Annotated[ServiceBroker | None, Depends(get_optional_service_broker)],
    management: Annotated[Any | None, Depends(get_optional_management)],
    protocol: Annotated[AgentCore | None, Depends(get_optional_protocol)],
    permanent: bool = Query(default=False),
) -> WorkflowSummaryView:
    if permanent:
        return await service.delete_archived_workflow(
            session,
            workflow_id=workflow_id,
            user=user,
            broker=broker,
            management=management,
            protocol=protocol,
        )
    return await service.archive_workflow(
        session,
        workflow_id=workflow_id,
        user=user,
        broker=broker,
        management=management,
        protocol=protocol,
    )


@router.post("/{workflow_id}/restore")
async def restore_workflow(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowDetailView:
    return await service.restore_workflow(session, workflow_id=workflow_id, user=user)


@router.get("/{workflow_id}/export")
async def export_workflow_yaml_route(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> WorkflowExportView:
    return await service.export_workflow(session, workflow_id=workflow_id, user=user)


@router.put("/{workflow_id}/rooms/{room_key}/connectors/{service_slug}")
async def set_workflow_connector(
    workflow_id: str,
    room_key: str,
    service_slug: str,
    req: WorkflowConnectorUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    broker: Annotated[ServiceBroker | None, Depends(get_optional_service_broker)],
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
        broker=broker,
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


@router.post("/{workflow_id}/sandbox/agents", status_code=201)
async def provision_workflow_sandbox_agents(
    workflow_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    management: Annotated[Any, Depends(get_required_management)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    broker: Annotated[ServiceBroker | None, Depends(get_optional_service_broker)],
    req: SandboxAgentsProvisionRequest | None = None,
) -> SandboxAgentsProvisionResult:
    return await service.provision_sandbox_agents(
        session,
        workflow_id=workflow_id,
        user=user,
        management=management,
        protocol=protocol,
        controller_id=req.controller_id if req is not None else None,
        broker=broker,
    )


@router.post("/{workflow_id}/promote")
async def promote_workflow(
    workflow_id: str,
    req: WorkflowPromoteRequest,
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    broker: Annotated[ServiceBroker | None, Depends(get_optional_service_broker)],
    management: Annotated[Any | None, Depends(get_optional_management)],
    protocol: Annotated[AgentCore | None, Depends(get_optional_protocol)],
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
        broker=broker,
        management=management,
        protocol=protocol,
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
    broker: Annotated[ServiceBroker | None, Depends(get_optional_service_broker)],
    management: Annotated[Any | None, Depends(get_optional_management)],
    protocol: Annotated[AgentCore | None, Depends(get_optional_protocol)],
) -> WorkflowDetailView:
    principal = caller_principal(user, is_admin)
    return await service.apply_to_live(
        session,
        fork_workflow_id=workflow_id,
        user=user,
        expected_live_revision=req.expected_live_revision,
        is_admin=principal.is_admin,
        is_operator=principal.is_operator,
        broker=broker,
        management=management,
        protocol=protocol,
    )
